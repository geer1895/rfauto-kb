"""Leak-free dataset export for surrogate models.

Turns a template family's recorded ``eval_point`` assets into a training set:
one row per evaluation point, the recorded parameters as features, the
recorded metrics (plus cost, channel and fidelity tier) as labels, and a group
key — the run or the study the point belongs to. The split into train / val /
test is done whole groups at a time, so no optimisation trajectory leaks from
one split into another; the split is deterministic for a seed.

A ``dataset_card.json`` lands next to the data: feature and label names with
the units as recorded, counts per split, min / median / max per numeric
column, the template and filters used, and the source asset ids every row
rests on.

Before anything is written, the rows and the card go through
:mod:`design_kb.security`: first scrubbed, then checked. If the check still
recognises anything — a user folder, an address, a secret — nothing is
written and the export refuses, naming the kinds of pattern found and never
the text. The data itself is copied from the records: nothing is invented,
rescaled, or filtered by anyone's judgement of what a good point is.
"""

from __future__ import annotations

import json
import os
import random
import secrets
import shutil
import statistics
import time
from pathlib import Path
from typing import Any

from .priors import _is_num
from .security import clean_and_scan
from .store import Store


class DatasetRefused(RuntimeError):
    """The privacy check recognised something in the rows or the card; nothing was written."""


_FORMATS = ("jsonl", "parquet")
_SPLITS = ("train", "val", "test")
_STANDING_NOTES = (
    "Values are copied from the records; nothing was rescaled between bands or substrates.",
    "Each cost was computed by its own run under its own objective and is comparable only "
    "within one objective.",
    "The split is by group (run or study), so no optimisation trajectory crosses a split boundary.",
)
_KEY_COLUMNS = ("group", "asset_id", "run_id", "study")

# Where design points are recorded: (asset kind, the field holding what was measured, point_kind).
# A trial records "metrics"; a whole run keeps what it measured under "outcome", and on a real
# library that is where most multi-metric points are.
_SOURCES = {
    "trials": (("eval_point", "metrics", "trial"),),
    "runs": (("design_run", "outcome", "run"),),
    "both": (("eval_point", "metrics", "trial"), ("design_run", "outcome", "run")),
}
_DERIVED_METHODS = {
    "trials": "dataset_export_from_recorded_eval_points_group_split_by_run_or_study",
    "runs": "dataset_export_from_recorded_design_runs_group_split_by_run_or_study",
    "both": "dataset_export_from_recorded_eval_points_and_design_runs_group_split_by_run_or_study",
}


def _gather_rows(
    store: Store,
    template: str,
    *,
    real_only: bool,
    split_by: str,
    points: str = "trials",
    include_unverified: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """One flat row per recorded design point of the family, plus counters."""
    if points not in _SOURCES:
        raise ValueError(f"points must be one of {tuple(_SOURCES)}, got {points!r}")
    sources = _SOURCES[points]
    rows: list[dict[str, Any]] = []
    feature_names: list[str] = []
    label_names: list[str] = []
    excluded = {"nda_root": 0, "fake_channel": 0, "incomplete": 0, "name_collision": 0}
    fallbacks = 0
    for kind, measured, point_kind in sources:
        for row in store.conn.execute(
            "SELECT a.asset_id, a.fields_json, "
            "EXISTS ("
            "  SELECT 1 FROM file_assets fa "
            "  JOIN files f ON f.file_id = fa.file_id "
            "  JOIN roots r ON r.id = f.root_id "
            "  WHERE fa.asset_id = a.asset_id AND r.nda = 1"
            ") AS is_nda "
            "FROM assets a "
            "WHERE a.kind = ? AND json_extract(a.fields_json, '$.template_family') = ?",
            (kind, template),
        ).fetchall():
            if row["is_nda"]:
                excluded["nda_root"] += 1
                continue
            fields = json.loads(row["fields_json"] or "{}")
            from .contract_bridge import is_contract_untrusted_for_prior

            if not include_unverified and is_contract_untrusted_for_prior(fields):
                excluded["contract_unverified"] = excluded.get("contract_unverified", 0) + 1
                continue
            tier = str(fields.get("fidelity_tier") or fields.get("channel") or "")
            if real_only and tier == "fake":
                excluded["fake_channel"] += 1
                continue
            raw_params = fields.get("params")
            raw_metrics = fields.get(measured)
            if not isinstance(raw_params, dict) or not isinstance(raw_metrics, dict):
                excluded["incomplete"] += 1
                continue
            params = {
                str(name): float(value)
                for name, value in raw_params.items()
                if _is_num(value)
            }
            metrics = {
                str(name): float(value)
                for name, value in raw_metrics.items()
                if _is_num(value)
            }
            if not params or not metrics:
                excluded["incomplete"] += 1
                continue
            run_id_raw = fields.get("run_id")
            study_raw = fields.get("study")
            run_id = str(run_id_raw).strip() if run_id_raw is not None and str(run_id_raw).strip() else None
            study = str(study_raw).strip() if study_raw is not None and str(study_raw).strip() else None
            group = run_id if split_by == "run" else study
            if group is None:
                group = study if split_by == "run" else run_id
            if group is None:
                group = f"asset:{row['asset_id']}"
                fallbacks += 1

            entry: dict[str, Any] = {
                "group": str(group),
                "asset_id": row["asset_id"],
                "run_id": run_id,
                "study": study,
            }
            if len(sources) > 1:
                entry["point_kind"] = point_kind
            labels: dict[str, Any] = {
                **metrics,
                "cost": float(fields["cost"]) if _is_num(fields.get("cost")) else None,
                "channel": fields.get("channel"),
                "fidelity_tier": tier or None,
            }
            collision = (set(params) & set(labels)) | (set(params) & set(_KEY_COLUMNS)) | (set(params) & set(entry))
            if collision:
                excluded["name_collision"] += 1
                continue
            for name in params:
                if name not in feature_names:
                    feature_names.append(name)
            for name in labels:
                if name not in label_names:
                    label_names.append(name)
            entry.update(params)
            entry.update(labels)
            rows.append(entry)

    units: dict[str, str] = {}
    for row in store.conn.execute(
        "SELECT a.fields_json FROM assets a "
        "WHERE a.kind = 'design_run' "
        "AND json_extract(a.fields_json, '$.template_family') = ? "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM file_assets fa "
        "  JOIN files f ON f.file_id = fa.file_id "
        "  JOIN roots r ON r.id = f.root_id "
        "  WHERE fa.asset_id = a.asset_id AND r.nda = 1"
        ")",
        (template,),
    ).fetchall():
        fields = json.loads(row["fields_json"] or "{}")
        recorded = fields.get("param_units")
        if isinstance(recorded, dict):
            for name, unit in recorded.items():
                units.setdefault(str(name), str(unit))

    meta = {
        "feature_names": sorted(feature_names),
        "label_names": sorted(label_names),
        "units": units,
        "excluded": excluded,
        "group_fallbacks": fallbacks,
        "points": points,
    }
    return rows, meta


def _split_groups(
    rows: list[dict[str, Any]], fractions: tuple[float, float, float], seed: int
) -> dict[str, set[str]]:
    """Split whole groups into train / val / test, deterministic for a seed."""
    groups = sorted({row["group"] for row in rows})
    rng = random.Random(seed)
    rng.shuffle(groups)
    n_groups = len(groups)
    n_train = min(n_groups, int(fractions[0] * n_groups + 0.5))
    n_val = min(n_groups - n_train, int(fractions[1] * n_groups + 0.5))
    bounds = {"train": groups[:n_train], "val": groups[n_train:n_train + n_val], "test": groups[n_train + n_val:]}
    # A split whose fraction is positive should not come out empty while three or more
    # groups exist: move one group over from the largest split.
    for name, fraction in zip(_SPLITS, fractions, strict=True):
        if fraction > 0 and n_groups >= 3 and not bounds[name]:
            donor = max(bounds, key=lambda key: len(bounds[key]))
            moved = bounds[donor].pop()
            bounds[name] = [moved]
    mapping = {name: set(groups_in) for name, groups_in in bounds.items()}
    seen: dict[str, str] = {}
    for name, groups_in in mapping.items():
        for group in groups_in:
            if group in seen:
                raise AssertionError(f"group {group!r} was placed in splits {seen[group]!r} and {name!r}")
            seen[group] = name
    return mapping


def _numeric_distributions(rows: list[dict[str, Any]], columns: list[str]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for column in columns:
        values = [row[column] for row in rows if isinstance(row.get(column), (int, float))]
        if not values:
            continue
        out[column] = {
            "min": round(min(values), 6),
            "median": round(statistics.median(values), 6),
            "max": round(max(values), 6),
        }
    return out


def _build_card(
    *,
    template: str,
    fmt: str,
    split_by: str,
    fractions: tuple[float, float, float],
    seed: int,
    real_only: bool,
    rows: list[dict[str, Any]],
    splits: dict[str, set[str]],
    meta: dict[str, Any],
) -> dict[str, Any]:
    feature_names = meta["feature_names"]
    numeric_columns = feature_names + [
        name for name in meta["label_names"] if name in ("cost",) or name not in ("channel", "fidelity_tier")
    ]
    return {
        "template": template,
        "format": fmt,
        "split_by": split_by,
        "fractions": list(fractions),
        "seed": seed,
        # Which records the rows come from: "trials", "runs" or "both".
        "points": meta["points"],
        "filters": {
            "real_only": real_only,
            "stand_in_channel_excluded": real_only,
            "excluded": meta["excluded"],
            "group_fallbacks": meta["group_fallbacks"],
        },
        "features": [
            {"name": name, "unit": meta["units"].get(name)} for name in feature_names
        ],
        "labels": [
            {"name": name, "unit": meta["units"].get(name)} for name in meta["label_names"]
        ],
        "label_units_note": "feature units are the recorded param_units where a run states them; "
        "metric units are embedded in the recorded metric names",
        "counts": {
            "rows": len(rows),
            "groups": len({row["group"] for row in rows}),
            **{
                name: {"rows": sum(1 for row in rows if row["group"] in splits[name]),
                       "groups": len(splits[name])}
                for name in _SPLITS
            },
        },
        "distributions": _numeric_distributions(rows, numeric_columns),
        "source_asset_ids": sorted(row["asset_id"] for row in rows),
        "notes": list(_STANDING_NOTES),
        "derived": True,
        "derived_method": _DERIVED_METHODS[meta["points"]],
    }


def _write_parquet(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ModuleNotFoundError as err:
        raise RuntimeError(
            "parquet export needs the optional dependency pyarrow "
            '(pip install -e ".[data]" or pip install pyarrow); jsonl always works'
        ) from err
    table = pa.table({column: [row.get(column) for row in rows] for column in columns})
    pq.write_table(table, path)


_PUBLISH_ATTEMPTS = 6  # waits 0.2, 0.4, 0.6, 0.8 and 1.0 s between them: three seconds in all


def _publish(partial: Path, out: Path) -> None:
    """Move the finished folder into place under its final name.

    Retried: on Windows a virus scanner or the file indexer holds a handle on a
    file that was just written for a moment, and the rename is refused until it
    lets go — seen whenever the machine was busy, never on a quiet one.
    """
    for attempt in range(_PUBLISH_ATTEMPTS):
        try:
            os.replace(partial, out)
            return
        except PermissionError:
            if attempt == _PUBLISH_ATTEMPTS - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


def export_dataset(
    store: Store,
    out_dir: str | Path,
    *,
    template: str,
    format: str = "jsonl",
    split_by: str = "run",
    real_only: bool = True,
    fractions: tuple[float, float, float] = (0.7, 0.15, 0.15),
    seed: int = 0,
    points: str = "trials",
) -> dict[str, Any]:
    """Write a leak-free surrogate-training dataset for one template family.

    One row per recorded design point: the parameters as features, what was
    measured (plus cost, channel, fidelity tier) as labels, ``group`` holding
    the run id or the study id per ``split_by``. ``points`` says which records
    are read: ``trials`` (``eval_point``, the default), ``runs`` (whole
    ``design_run`` records, which keep several metrics under ``outcome``), or
    ``both`` — then each row says which it is under ``point_kind``. Splits are
    whole groups; determinism is per seed. ``format`` is ``jsonl`` (always
    available) or ``parquet`` (needs the optional pyarrow dependency). The
    dataset is built in a temporary sibling folder and renamed into place; an
    existing dataset folder is never overwritten — the export refuses instead.

    Everything about to be written is scrubbed and then checked with
    :mod:`design_kb.security` before grouping so rewritten group keys never
    drop rows; if the check still recognises anything, nothing is written and
    :class:`DatasetRefused` names the kinds of pattern found (never the text
    itself).

    Returns ``{"template", "rows", "splits", "files", "card", "derived",
    "derived_method"}`` where ``splits`` maps each of ``train`` / ``val`` /
    ``test`` to ``{"rows", "groups", "file"}`` and ``files`` are names relative
    to ``out_dir``.
    """
    if format not in _FORMATS:
        raise ValueError(f"format must be one of {_FORMATS}, got {format!r}")
    if split_by not in ("run", "study"):
        raise ValueError(f"split_by must be 'run' or 'study', got {split_by!r}")
    if len(fractions) != 3 or any(not isinstance(f, (int, float)) or f < 0 for f in fractions):
        raise ValueError(f"fractions must be three non-negative numbers, got {fractions!r}")
    if abs(sum(float(f) for f in fractions) - 1.0) > 1e-6:
        raise ValueError(f"fractions must sum to 1, got {fractions!r}")

    rows, meta = _gather_rows(store, template, real_only=real_only, split_by=split_by, points=points)
    if not rows:
        raise ValueError(f"no usable evaluation points recorded for template {template!r} (points={points})")

    # Scrub and verify before splitting/card building so group keys never drift.
    cleaned_payload, findings = clean_and_scan({
        "template": template,
        "rows": rows,
        "meta": {
            "feature_names": meta["feature_names"],
            "label_names": meta["label_names"],
            "units": meta["units"],
        },
    })
    if findings:
        kinds = sorted({item["pattern"] for item in findings})
        raise DatasetRefused(
            f"{len(findings)} thing(s) the privacy check recognises are still in the dataset "
            f"(pattern kind(s): {', '.join(kinds)}); nothing was written"
        )
    clean_template = cleaned_payload["template"]
    clean_rows = cleaned_payload["rows"]
    clean_meta = {
        **meta,
        "feature_names": cleaned_payload["meta"]["feature_names"],
        "label_names": cleaned_payload["meta"]["label_names"],
        "units": cleaned_payload["meta"]["units"],
    }

    splits = _split_groups(clean_rows, (float(fractions[0]), float(fractions[1]), float(fractions[2])), seed)
    card = _build_card(
        template=clean_template, fmt=format, split_by=split_by,
        fractions=tuple(float(f) for f in fractions),
        seed=seed, real_only=real_only, rows=clean_rows, splits=splits, meta=clean_meta,
    )
    card, card_findings = clean_and_scan(card)
    if card_findings:
        kinds = sorted({item["pattern"] for item in card_findings})
        raise DatasetRefused(
            f"{len(card_findings)} thing(s) the privacy check recognises are still in the dataset "
            f"(pattern kind(s): {', '.join(kinds)}); nothing was written"
        )

    out = Path(out_dir)
    if out.exists():
        raise FileExistsError(f"dataset folder already exists, not overwriting it: pass a new folder ({out})")
    partial = out.with_name(f"{out.name}.{os.getpid()}.{secrets.token_hex(4)}.partial")
    partial.mkdir(parents=True)
    try:
        columns = [
            "group", "asset_id", "run_id", "study",
            *(["point_kind"] if clean_meta["points"] == "both" else []),
            *clean_meta["feature_names"], *clean_meta["label_names"],
        ]
        ext = "jsonl" if format == "jsonl" else "parquet"
        for name in _SPLITS:
            split_rows = [row for row in clean_rows if row["group"] in splits[name]]
            target = partial / f"{name}.{ext}"
            if format == "jsonl":
                with target.open("w", encoding="utf-8") as handle:
                    for row in split_rows:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            else:
                _write_parquet(target, split_rows, columns)
        (partial / "dataset_card.json").write_text(
            json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        _publish(partial, out)
    except BaseException:
        if partial.exists():
            shutil.rmtree(partial, ignore_errors=True)
        raise

    files = [f"{name}.{ext}" for name in _SPLITS] + ["dataset_card.json"]
    return {
        "template": clean_template,
        "rows": len(clean_rows),
        "splits": {
            name: {
                "rows": sum(1 for row in clean_rows if row["group"] in splits[name]),
                "groups": len(splits[name]),
                "file": f"{name}.{ext}",
            }
            for name in _SPLITS
        },
        "files": files,
        "card": card,
        "derived": True,
        "derived_method": _DERIVED_METHODS[clean_meta["points"]],
    }
