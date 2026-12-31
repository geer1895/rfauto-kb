"""Standalone solver point folders: a raw curve next to the record of what was run.

Such a folder has no ``meta.json``. It is recognised by its ``sparams.csv``.
What sits next to the curve varies:

- ``sparams.mask.json``: which entries were measured and which were filled in;
- ``calib.json``: the geometry asked for (``design_params``) and the geometry
  really built (``calib_params``), with a verdict;
- ``verdict.json``: a verdict;
- ``port_beta.csv``, the driver scripts, logs, and a ``fdtd/`` folder of raw
  solver output.

The curve does not refer to its record in any way; they belong together by
sitting in the same folder. The ``pt`` name inside ``calib.json`` usually equals
the folder name, and when it does not that is reported rather than resolved.

No solver channel is recorded in these folders, so none is claimed: the
fidelity tier is ``unknown`` and the hints that are present are listed.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..readers.sparams_csv import looks_like_sparams, read_sparams_csv
from .catalog import catalog_fields
from .rfauto_common import SENSITIVE_KEYS, load_json, pick_params, redact
from .rfauto_run import _campaign

_RECORDS = ("calib.json", "sparams.mask.json", "verdict.json")
_COMPANION_FILES = frozenset(
    {
        "calib.json",
        "sparams.mask.json",
        "verdict.json",
        "port_beta.csv",
        "_rfauto_runner.py",
        "simulation.py",
    }
)
_HINTS = {
    "fdtd": "fdtd folder",
    "port_beta.csv": "port_beta.csv",
    "_rfauto_runner.py": "_rfauto_runner.py",
    "simulation.py": "simulation.py",
}


class RfautoPointConnector:
    id = "rfauto_point"
    version = "2"
    extensions = ("csv",)
    # Also a trigger: the curve is what makes the folder, and it sorts after the
    # files it has to claim ("calib.json", "port_beta.csv"), so it must go first.
    triggers = ("sparams.csv", "sparameters.csv", "s_params.csv")

    def accepts(self, path: Path) -> bool:
        """Only the CSV files that hold S-parameters; other tables fall through."""
        return looks_like_sparams(Path(path))

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        info = read_sparams_csv(ctx.file.path)
        if info is None:
            raise ValueError("not an S-parameter table after all")
        folder = ctx.file.path.parent
        files = _folder_files(folder)
        records = {name: load_json(folder / name)[0] for name in _RECORDS}
        calib = records["calib.json"] if isinstance(records["calib.json"], dict) else None
        mask = records["sparams.mask.json"] if isinstance(records["sparams.mask.json"], dict) else None
        verdict = records["verdict.json"] if isinstance(records["verdict.json"], dict) else None

        # Claim only explicit companion files so unrelated PDFs/schematics/notes are preserved.
        companions = [
            rel
            for rel in files
            if rel != ctx.file.name
            and (rel.lower() in _COMPANION_FILES or rel.lower().endswith(".log"))
        ]
        if companions:
            ctx.claim(*companions)
        if (folder / "fdtd").is_dir():
            ctx.ignore_dir("fdtd")

        rel_clean = ctx.file.rel_path.rsplit("#", 1)[-1]
        campaign = _campaign(rel_clean)
        rel_folder = Path(rel_clean).parent.as_posix()
        common = {
            "campaign": campaign,
            "folder": rel_folder,
            "point": folder.name,
            "fidelity_tier": "unknown",  # no solver channel is recorded here
            "real_solver": False,
        }
        hints = sorted(label for name, label in _HINTS.items() if (folder / name).exists())
        tags = ["rfauto", "s_param", "sparams_csv"]
        if info.dialect != "openems":
            tags.append(info.dialect)
        curve_text = f"{folder.name} sparams.csv {rel_folder}"
        if info.comments:
            curve_text = f"{curve_text} {' '.join(str(redact(str(c))) for c in info.comments[:12])}"
        port_names = getattr(info, "port_names", None)
        if isinstance(port_names, dict):
            pn_vals = [str(redact(str(v))).strip() for v in port_names.values() if str(v).strip()]
            if pn_vals:
                curve_text = f"{curve_text} {' '.join(pn_vals)}"
        curve = AssetDraft(
            kind="s_param",
            title=f"{folder.name} {ctx.file.name}",
            locator="curve",
            text=curve_text,
            fields={
                **catalog_fields(ctx.file),
                **common,
                **info.to_fields(),
                "file": ctx.file.name,
                # Which entries were measured and which were filled in is the
                # solver's own statement, kept as written.
                "mask": redact(mask) if mask else None,
                "solver_hints": hints,
            },
            tags=tags,
            level=Level.PARSED,
        )
        drafts = [curve]
        if calib or verdict:
            drafts.append(_point_record(ctx, common, calib, verdict, hints, info))
        return drafts


def _point_record(
    ctx: ExtractContext,
    common: dict,
    calib: dict | None,
    verdict: dict | None,
    hints: list[str],
    info: Any,
) -> AssetDraft:
    params_block, params_key = pick_params(calib)
    params: dict[str, float] = {}
    params_other: dict[str, Any] = {}
    units: dict[str, str] = {}
    if params_block:
        for name, spec in params_block.items():
            if isinstance(spec, dict):
                val = spec.get("value")
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                    params[str(name)] = val
                elif val is not None:
                    params_other[str(name)] = redact(val)
                if isinstance(spec.get("unit"), str):
                    units[str(name)] = spec["unit"]
            elif isinstance(spec, (int, float)) and not isinstance(spec, bool) and math.isfinite(spec):
                params[str(name)] = spec
            else:
                params_other[str(name)] = redact(spec)
    recorded_verdict = None
    for source in (calib, verdict):
        if isinstance(source, dict) and source.get("verdict") is not None:
            recorded_verdict = source["verdict"]
            break
    pt = calib.get("pt") if isinstance(calib, dict) else None
    # Everything else the record states (its own metrics, mesh, timing) is kept as
    # written, except whatever identifies the machine.
    rest = {
        key: redact(value)
        for key, value in (calib or {}).items()
        if key not in ("params", "calib_params", "design_params", "changed", "verdict")
        and str(key).lower() not in SENSITIVE_KEYS
    }
    return AssetDraft(
        kind="design_point",
        title=f"{common['point']} · design point · {recorded_verdict or 'verdict not recorded'}",
        locator="point",
        text=" ".join(
            [
                common["point"], common["folder"],
                str(calib.get("template") or "") if calib else "",
                *map(str, params),
                str(recorded_verdict or ""),
            ]
        ),
        fields={
            **common,
            "template_family": calib.get("template") if isinstance(calib, dict) else None,
            "params": params,
            "params_other": params_other,
            "param_units": units,
            "param_source": params_key,
            "design_params": redact(calib.get("design_params")) if calib else None,
            "calib_params": redact(calib.get("calib_params")) if calib else None,
            "changed": redact(calib.get("changed")) if calib else None,
            "pt": pt,
            "pt_matches_folder": (pt == common["point"]) if isinstance(pt, str) else None,
            "verdict": recorded_verdict,  # as written, or None when nobody wrote one
            "verdict_record": redact(verdict) if verdict else None,
            "recorded": rest,
            "curve": {"file": ctx.file.name, "n_ports": info.n_ports, "n_points": info.n_points,
                      "f_min_hz": info.f_min_hz, "f_max_hz": info.f_max_hz},
            "solver_hints": hints,
            "source": "solver point folder (curve and records joined by folder)",
        },
        tags=["rfauto", "design_point", str(recorded_verdict or "no_verdict")],
        level=Level.PARSED,
        evidence={"file": "calib.json" if calib else "verdict.json"},
        parent="curve",
    )


def _folder_files(folder: Path) -> list[str]:
    try:
        with os.scandir(folder) as entries:
            return sorted(entry.name for entry in entries if entry.is_file(follow_symlinks=False))
    except OSError:
        return []
