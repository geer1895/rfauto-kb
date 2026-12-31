"""rfauto run folders: what a run recorded, in every shape seen in a real lake.

A run folder is owned by its ``meta.json``. Next to it may sit the recipe
snapshot, a single result (metrics, Touchstone files, figures), a whole tuning
study (``trials/trial_<n>.json``), a surrogate calibration (``calibration/``),
solver working folders with raw curves, and sometimes a manifest with
fingerprints. One asset describes the run; every trial, calibration sample and
curve file gets its own asset, so a search lands on the exact record.

What is recorded, and where it comes from:

- ``template_family``, ``channel``, ``fidelity_tier``: the run's model and the
  solver channel it names, classified as real, stand-in or mixed.
- ``params``: the values actually evaluated where the run says so, else the
  values requested in the recipe. The source is kept per parameter.
- ``outcome``, ``cost``, ``checks``, ``diagnosis``: copied under the names the
  producing tool used. No statistic is recomputed here.
- ``verdict``: a run folder records that it finished, not whether the design
  passed. It is stored as ``not_recorded`` and never upgraded. Where a file
  does carry a verdict (a calibration gate), it is kept under its own name.
- ``integrity``: whether the files still match the fingerprints the tool wrote
  down. Folders without fingerprints say so; they are not dropped.
- ``campaign``, ``study``, ``seed``: kept so that runs which happen to share a
  design point are not folded into one. One study often continues across
  several folders; the trial numbers carry over.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..readers.sparams_csv import read_sparams_csv
from ..readers.touchstone import read_touchstone
from .rfauto_common import (
    check_integrity,
    fidelity_tier,
    load_json,
    load_meta,
    load_yaml,
    pick_params,
    redact,
)

_ENTRY = "meta.json"
_SIGNATURES = ("recipe.snapshot.yaml", "results/metrics.json", "manifest.json")
_NUMBER = (int, float)
_TOUCHSTONE_NAME = re.compile(r"\.s\d+p$|\.ts$")
_MAX_CURVES = 200
_MAX_POINTS = 2000  # trials or calibration samples turned into assets, per run
_DEPTH = 4
_SKIP_DIRS = (".aedtresults",)


class RfautoRunConnector:
    id = "rfauto_run"
    version = "4"
    extensions: tuple[str, ...] = ()  # found through its trigger, never by extension
    triggers = (_ENTRY,)

    def accepts(self, path: Path) -> bool:
        if Path(path).name.lower() != _ENTRY:
            return False
        folder = Path(path).parent
        return any((folder / name).is_file() for name in _SIGNATURES)

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        folder = ctx.file.path.parent
        meta, error = load_meta(ctx.file.path)
        if meta is None:
            raise ValueError(f"cannot read {_ENTRY}: {error}")
        recipe, recipe_error = load_yaml(folder / "recipe.snapshot.yaml")
        metrics, _metrics_error = load_json(folder / "results/metrics.json")
        manifest, manifest_error = (
            load_json(folder / "manifest.json")
            if (folder / "manifest.json").is_file() else (None, None)
        )
        report_text = _read_if_present(folder / "report.md")

        model = _text(meta.get("model"))
        adapter = _text(meta.get("adapter"))
        tier = fidelity_tier(adapter)
        run_id = _text(meta.get("run_id")) or folder.name
        campaign = _campaign(ctx.file.rel_path)

        params, units, sources, other = _collect_params(recipe, metrics, meta)
        objectives = redact(recipe.get("objectives")) if isinstance(recipe, dict) else None
        band = _band(metrics, objectives)
        sweep = _sweep(recipe, metrics, meta)

        listing = _list_folder(folder)
        curves = _curves(folder)
        trials = _trials(folder)
        calibration = _calibration(folder)
        extras = {
            name: redact(payload)
            for name, rel in (
                ("gate", "gate.json"),
                ("autotune", "autotune.json"),
                ("fidelity_delta", "results/fidelity_delta.json"),
            )
            if (folder / rel).is_file()
            for payload in (load_json(folder / rel)[0],)
            if isinstance(payload, dict)
        }

        diagnosis = redact(metrics.get("diagnosis")) if isinstance(metrics, dict) else None
        outcome = (
            redact(metrics.get("metrics"))
            if isinstance(metrics, dict) and metrics.get("metrics") is not None
            else redact(meta.get("metrics"))
        )

        fields: dict[str, Any] = {
            "run_id": run_id,
            "run_shape": "standard_run",
            "campaign": campaign,
            "study": meta.get("study_name"),
            "seed": meta.get("seed") if meta.get("seed") is not None else meta.get("optuna_seed"),
            # As the tool recorded it: the head of the repository around its working folder when the
            # run was made. That is the tool's own revision only when it ran inside its repository.
            "commit": meta.get("git_sha"),
            "template_family": model,
            "channel": adapter,
            "fidelity_tier": tier,
            "real_solver": tier not in ("fake", "unknown", "mixed"),
            "status": meta.get("status"),
            "verdict": "not_recorded",
            "timestamp": meta.get("timestamp"),
            "package_version": meta.get("package_version"),
            "schema_version": meta.get("schema_version"),
            "recipe_schema_version": recipe.get("schema_version") if isinstance(recipe, dict) else None,
            "notes": redact(recipe.get("notes")) if isinstance(recipe, dict) else None,
            "band_ghz": band,
            "freq_range_ghz": sweep,
            "objectives": objectives,
            "params": params,
            "param_units": units,
            "param_source": sources,
            "param_values_other": other,
            "bounds": _bounds(recipe),
            "substrate": other.get("substrate"),
            "outcome": outcome,
            "cost": metrics.get("cost") if isinstance(metrics, dict) else None,
            "checks": redact(metrics.get("checks")) if isinstance(metrics, dict) else None,
            "diagnosis": diagnosis,
            "algorithm": meta.get("algorithm"),
            "wall_s": meta.get("wall_s"),
            "limits": redact(recipe.get("limits")) if isinstance(recipe, dict) else None,
            "export": redact(recipe.get("export")) if isinstance(recipe, dict) else None,
            "solver": _solver(recipe),
            "integrity": check_integrity(folder, manifest, manifest_error),
            "curves": curves,
            "trials": trials["summary"],
            "calibration": calibration["summary"],
            **extras,
            "figures": [entry["path"] for entry in listing["files"] if entry["path"].lower().endswith(".png")],
            "files": listing["files"],
            "n_files": listing["n_files"],
            "bytes": listing["bytes"],
            "folders_not_listed": listing["folders_not_listed"],
            "meta_keys_present": meta.get("meta_keys_present"),
            "recipe_readable": recipe_error is None,
            "recipe_error": recipe_error,
            "metrics_recorded": isinstance(metrics, dict),
            "source": "rfauto run folder",
        }
        # The folder belongs to this run: list its files and watch them for change,
        # so a new trial re-reads the run even though meta.json itself never moved.
        # Solver output folders with thousands of files are counted, not tracked.
        ctx.claim(*[entry["path"] for entry in listing["files"]])
        ctx.ignore_dir(*listing["folders_not_listed"])

        title = " · ".join(
            part for part in (model or "unknown model", tier, _band_label(params, band, sweep)) if part
        )
        text = "\n".join(
            part for part in (
                title,
                _text(fields["notes"]),
                " ".join(params),
                " ".join(outcome) if isinstance(outcome, dict) else "",
                _diagnosis_text(diagnosis),
                report_text or "",
            )
            if part
        )
        run = AssetDraft(
            kind="design_run", title=title, locator="run", text=text, fields=fields,
            tags=["rfauto", "design_run", tier, model or "unknown"], level=Level.PARSED,
            method="deterministic",
        )
        drafts: list[AssetDraft] = [run]
        common = {
            "run_id": run_id, "campaign": campaign, "study": fields["study"],
            "template_family": model, "channel": adapter, "fidelity_tier": tier,
            "real_solver": fields["real_solver"],
        }
        for curve in curves:
            if curve.get("kind") == "limit":
                continue
            drafts.append(_curve_asset(curve, common, folder))
        seen_points: dict[str, int] = {}
        for point in trials["points"]:
            drafts.append(_point_asset(point, common, "trial", seen_points))
        for point in calibration["points"]:
            drafts.append(_point_asset(point, common, "calibration_sample", seen_points))
        return drafts


# ------------------------------------------------------------------ child assets
def _curve_asset(curve: dict, common: dict, folder: Path) -> AssetDraft:
    rel = curve["file"]
    name = Path(rel).name
    curve_kind = str(curve.get("kind") or "unknown")
    fields = {**{key: value for key, value in curve.items() if key != "file"},
              **common, "file": rel}
    tpl = str(common.get("template_family") or "")
    extra_parts: list[str] = []
    if tpl and ("_" in tpl or "-" in tpl):
        extra_parts.append(tpl.replace("_", " ").replace("-", " "))
    if curve_kind == "touchstone":
        sidecar, _error = load_json(folder / f"{rel}.meta.json")
        if isinstance(sidecar, dict):
            red_sc = redact(sidecar)
            fields["sidecar"] = red_sc
            for cm in (red_sc.get("comments") or [])[:12]:
                if isinstance(cm, str) and cm.strip():
                    extra_parts.append(cm.strip()[:200])
            pnames = red_sc.get("port_names")
            if isinstance(pnames, dict):
                for pv in pnames.values():
                    if isinstance(pv, str) and pv.strip():
                        extra_parts.append(pv.strip())
        else:
            fields["sidecar"] = None
    curve_text = (
        f"{tpl} {name} {Path(rel).parent.name} {common['fidelity_tier']} {common['run_id']}"
        + (f" {' '.join(extra_parts)}" if extra_parts else "")
    )
    return AssetDraft(
        kind="s_param",
        title=f"{common['template_family'] or 'run'} {name}",
        locator=f"s_param:{rel}",
        text=curve_text,
        fields=fields,
        tags=["rfauto", "s_param", common["fidelity_tier"], curve_kind],
        level=Level.PARSED,
        parent="run",
    )


def _point_asset(point: dict, common: dict, kind: str, seen: dict[str, int] | None = None) -> AssetDraft:
    label = "trial" if kind == "trial" else "calibration sample"
    number = point.get("trial_number", point.get("sample_number"))
    if number is None:
        source_file = str(point.get("source_file") or "")
        base_id = Path(source_file).stem or "unnamed"
    else:
        base_id = str(number)
    locator = f"{kind}:{base_id}"
    if seen is not None:
        seen[locator] = seen.get(locator, 0) + 1
        if seen[locator] > 1:
            locator = f"{locator}#{seen[locator]}"
    cost = point.get("cost")
    title = f"{common['template_family'] or 'run'} · {label} {base_id}"
    if isinstance(cost, _NUMBER):
        title += f" · cost {cost:g}"
    return AssetDraft(
        kind="eval_point",
        title=title,
        locator=locator,
        text=" ".join([title, *map(str, point.get("params") or {})]),
        fields={**common, **point, "point_kind": kind},
        tags=["rfauto", "eval_point", kind, common["fidelity_tier"]],
        level=Level.PARSED,
        evidence={"file": point.get("source_file")},
        parent="run",
    )


# ----------------------------------------------------------------------- helpers
def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _campaign(rel_path: str) -> str:
    """The top-level folder a run sits in; empty for runs at the root of the lake."""
    parts = Path(rel_path).parts
    return parts[0] if len(parts) > 2 else ""


def _finite(value: Any) -> bool:
    return isinstance(value, _NUMBER) and not isinstance(value, bool) and math.isfinite(value)


def _value_and_unit(spec: Any) -> tuple[Any, str | None]:
    if isinstance(spec, dict):
        return spec.get("value"), _text(spec.get("unit"))
    return spec, None


def _collect_params(
    recipe: dict | None, metrics: dict | None, meta: dict | None
) -> tuple[dict[str, float], dict[str, str], dict[str, str], dict[str, Any]]:
    """Values, units, the source of each value, and non-numeric entries.

    Order of authority: what the run says it evaluated beats what the recipe
    asked for. Inside one record, ``params`` beats ``calib_params`` beats
    ``design_params``.
    """
    values: dict[str, float] = {}
    units: dict[str, str] = {}
    sources: dict[str, str] = {}
    other: dict[str, Any] = {}
    recipe_block, recipe_key = pick_params(recipe)
    if recipe_block:
        for name, spec in recipe_block.items():
            value, unit = _value_and_unit(spec)
            if unit:
                units[str(name)] = unit
            if _finite(value):
                values[str(name)] = float(value)
                sources[str(name)] = f"recipe.{recipe_key}"
            elif value is not None:
                other[str(name)] = redact(value)
    # meta is read first so that the result record wins wherever both speak.
    for label, record in (("meta", meta), ("metrics", metrics)):
        block, key = pick_params(record)
        if not block:
            continue
        for name, spec in block.items():
            value, unit = _value_and_unit(spec)
            if unit:
                units.setdefault(str(name), unit)
            if _finite(value):
                values[str(name)] = float(value)
                sources[str(name)] = f"{label}.{key}"
    if recipe_block:  # older records place the evaluated design values at the top level
        for label, record in (("meta", meta), ("metrics", metrics)):
            if not isinstance(record, dict):
                continue
            for name in recipe_block:
                value = record.get(name)
                if _finite(value):
                    values[str(name)] = float(value)
                    sources[str(name)] = f"{label}.top_level"
    return values, units, sources, other


def _solver(recipe: dict | None) -> str | None:
    setup = recipe.get("setup") if isinstance(recipe, dict) else None
    return _text(setup.get("solver")) if isinstance(setup, dict) else None


def _bounds(recipe: dict | None) -> dict | None:
    if not isinstance(recipe, dict):
        return None
    optimization = recipe.get("optimization")
    block = optimization.get("params") if isinstance(optimization, dict) else None
    return redact(block) if isinstance(block, dict) and block else None


def _first_band(objectives: Any) -> list | None:
    if isinstance(objectives, list):
        for objective in objectives:
            if isinstance(objective, dict) and isinstance(objective.get("band"), list):
                return objective["band"]
    return None


def _band(metrics: dict | None, objectives: Any) -> list | None:
    if isinstance(metrics, dict) and isinstance(metrics.get("band_ghz"), list):
        return list(metrics["band_ghz"])
    return _first_band(objectives)


def _sweep(recipe: dict | None, metrics: dict | None, meta: dict | None) -> list | None:
    setup = recipe.get("setup") if isinstance(recipe, dict) else None
    for candidate in (
        setup.get("freq_range_ghz") if isinstance(setup, dict) else None,
        metrics.get("freq_range_ghz") if isinstance(metrics, dict) else None,
        meta.get("freq_range_ghz") if isinstance(meta, dict) else None,
    ):
        if isinstance(candidate, list):
            return list(candidate)
    return None


def _band_label(params: dict, band: list | None, sweep: list | None) -> str | None:
    if _finite(params.get("f0_ghz")):
        return f"{params['f0_ghz']:g} GHz"
    for span in (band, sweep):
        if isinstance(span, list) and len(span) == 2 and all(_finite(item) for item in span):
            return f"{span[0]:g}-{span[1]:g} GHz"
    return None


def _diagnosis_text(diagnosis: Any) -> str:
    if not isinstance(diagnosis, dict):
        return ""
    lines = []
    for item in diagnosis.get("diagnoses") or []:
        if isinstance(item, dict):
            lines.append(" ".join(str(part) for part in (item.get("description"), item.get("hint")) if part))
    lines.extend(str(item) for item in diagnosis.get("suggestions") or [])
    return "\n".join(line for line in lines if line)


def _read_if_present(path: Path) -> str | None:
    try:
        from ..textutil import read_text_auto

        return read_text_auto(path)
    except OSError:
        return None


def _walk(folder: Path):
    """(relative posix path, path) for every file up to a bounded depth."""
    stack = [(folder, 0, "")]
    while stack:
        directory, depth, rel = stack.pop()
        try:
            with os.scandir(directory) as entries:
                listing = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in listing:
            path = f"{rel}/{entry.name}" if rel else entry.name
            if entry.is_dir(follow_symlinks=False):
                if depth < _DEPTH and not entry.name.endswith(_SKIP_DIRS):
                    stack.append((Path(entry.path), depth + 1, path))
            elif entry.is_file(follow_symlinks=False):
                yield path, Path(entry.path)


def _curves(folder: Path) -> list[dict]:
    """Touchstone and S-parameter CSV files anywhere in the run, each read once.

    Raw curves sit in different places per solver: ``results/``, a calibration
    point folder, or a ``fdtd/`` folder one level down. All are looked at.
    """
    found: list[dict] = []
    for rel, path in _walk(folder):
        if len(found) >= _MAX_CURVES:
            found.append({"file": rel, "kind": "limit", "issues": ["curve limit for one run reached"]})
            break
        lower = rel.lower()
        name_lower = Path(lower).name
        if _TOUCHSTONE_NAME.search(lower):
            try:
                info = read_touchstone(path)
            except (OSError, ValueError) as exc:
                found.append({"file": rel, "kind": "touchstone", "issues": [f"unreadable: {exc}"]})
                continue
            found.append({"file": rel, "kind": "touchstone", **info.to_fields()})
        elif lower.endswith(".csv") and ("sparam" in name_lower or "s_param" in name_lower):
            try:
                info = read_sparams_csv(path)
            except (OSError, ValueError) as exc:
                info = None
                found.append({"file": rel, "kind": "sparams_csv", "issues": [f"unreadable: {exc}"]})
            if info is not None:
                mask_path = path.with_suffix(".mask.json")
                mask, _error = load_json(mask_path)
                found.append({
                    "file": rel, "kind": "sparams_csv", **info.to_fields(),
                    "point": path.parent.name,
                    # Which entries were measured and which were filled in is the
                    # solver's own statement, kept as written.
                    "mask": redact(mask) if isinstance(mask, dict) else None,
                })
    return found


def _trials(folder: Path) -> dict:
    """Every ``trials/trial_<n>.json``: one evaluated point of a tuning study."""
    points: list[dict] = []
    costs: list[float] = []
    cache_hits = 0
    numbers: list[int] = []
    directory = folder / "trials"
    if directory.is_dir():
        files = sorted(
            (entry for entry in os.scandir(directory)
             if entry.is_file() and entry.name.lower().endswith(".json")),
            key=lambda entry: _trial_key(entry.name),
        )
        for entry in files[:_MAX_POINTS]:
            payload, error = load_json(Path(entry.path))
            if not isinstance(payload, dict):
                continue
            point = redact(payload) or {}
            point["source_file"] = f"trials/{entry.name}"
            if not isinstance(point.get("trial_number"), int):
                match = re.search(r"(\d+)", entry.name)
                if match:
                    point["trial_number"] = int(match.group(1))
            if point.get("cache_hit") is True:
                cache_hits += 1
            if _finite(point.get("cost")):
                costs.append(float(point["cost"]))
            if isinstance(point.get("trial_number"), int):
                numbers.append(point["trial_number"])
            points.append(point)
    best = None
    if costs:
        lowest = min(
            (point for point in points if _finite(point.get("cost"))),
            key=lambda point: float(point["cost"]),
        )
        best = {
            "trial_number": lowest.get("trial_number"), "cost": lowest["cost"],
            "params": lowest.get("params"), "metrics": lowest.get("metrics"),
        }
    summary = None
    if points or numbers:
        summary = {
            "n": len(points),
            "first": min(numbers) if numbers else None,
            "last": max(numbers) if numbers else None,
            "cost_min": min(costs) if costs else None,
            "cost_max": max(costs) if costs else None,
            "cache_hits": cache_hits,
            "best_by_recorded_cost": best,
        }
    return {"points": points, "summary": summary}


def _trial_key(name: str) -> int:
    match = re.search(r"(\d+)", name)
    return int(match.group(1)) if match else 0


def _calibration(folder: Path) -> dict:
    """``calibration/``: the gate's verdict, the samples and the surrogate, as written."""
    directory = folder / "calibration"
    if not directory.is_dir():
        return {"points": [], "summary": None}
    gate, _error = load_json(directory / "gate.json")
    samples, _error = load_json(directory / "samples.json")
    surrogate, _error = load_json(directory / "surrogate.json")
    points: list[dict] = []
    samples_block = samples.get("samples") if isinstance(samples, dict) else None
    if isinstance(samples_block, list):
        for number, sample in enumerate(samples_block[:_MAX_POINTS], start=1):
            if isinstance(sample, dict):
                points.append({
                    "sample_number": number,
                    **(redact(sample) or {}),
                    "source_file": "calibration/samples.json",
                })
    summary = None
    if any(isinstance(payload, dict) for payload in (gate, samples, surrogate)):
        summary = {
            "gate": redact(gate) if isinstance(gate, dict) else None,
            "samples": {
                "n": len(points),
                "bounds": redact(samples.get("bounds")) if isinstance(samples, dict) else None,
                "objectives": redact(samples.get("objectives")) if isinstance(samples, dict) else None,
                "design": redact(samples.get("design")) if isinstance(samples, dict) else None,
            } if isinstance(samples, dict) else None,
            "surrogate": redact(surrogate) if isinstance(surrogate, dict) else None,
        }
    return {"points": points, "summary": summary}


def _count_files(folder: Path) -> int:
    total = 0
    for _root, _dirs, files in os.walk(folder):
        total += len(files)
    return total


def _list_folder(folder: Path, *, max_entries: int = 2000, max_depth: int = _DEPTH) -> dict:
    """A bounded listing: every file by name and size up to a cap, then counts."""
    entries: list[dict] = []
    total = 0
    size = 0
    not_listed: dict[str, int] = {}
    stack = [(folder, 0, "")]
    while stack:
        directory, depth, rel = stack.pop()
        try:
            with os.scandir(directory) as it:
                listing = sorted(it, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in listing:
            path = f"{rel}/{entry.name}" if rel else entry.name
            if entry.is_dir(follow_symlinks=False):
                deep = entry.name.endswith(".aedtresults") or depth >= max_depth
                if deep:
                    not_listed[path] = _count_files(Path(entry.path))
                    total += not_listed[path]
                else:
                    stack.append((Path(entry.path), depth + 1, path))
            elif entry.is_file(follow_symlinks=False):
                total += 1
                try:
                    file_size = entry.stat().st_size
                except OSError:
                    file_size = 0
                size += file_size
                if len(entries) < max_entries:
                    entries.append({"path": path, "size": file_size})
    return {
        "files": entries,
        "n_files": total,
        "bytes": size,
        "folders_not_listed": not_listed,
    }


def describe(file: FileRecord) -> dict:
    """Folder-level facts for connectors that handle other run shapes."""
    return {
        "folder": file.path.parent.name if file.path else "",
        "campaign": _campaign(file.rel_path),
        "rel_folder": Path(file.rel_path).parent.as_posix(),
    }
