"""Read an Ansys Electronics Desktop project through PyAEDT. A script, run in a process of its own.

    python -m design_kb.ansys_probe <copy of the project> --out <result.json> [--version 2025.1]

The connector (``design_kb.connectors.ansys``) copies a project into the
library's scratch folder and starts this script on the copy, with a time
limit. Starting AEDT has its own idea of how long it takes, so it is kept away
from the process that is scanning.

Every read below is tried on its own. What AEDT would not tell is written down
under ``unread``; nothing is filled in by guessing. Variables come back as they
were written in the design ("L_free / 2"), not as numbers: a value computed from
an expression is AEDT's business, not ours.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

MAX_LIST = 2000

_DESIGN_CLASS_NAMES = {
    "HFSS": "Hfss",
    "HFSS 3D Layout": "Hfss3dLayout",
    "Maxwell 3D": "Maxwell3d",
    "Maxwell 2D": "Maxwell2d",
    "Q3D Extractor": "Q3d",
    "2D Extractor": "Q2d",
    "Circuit": "Circuit",
    "Circuit Design": "Circuit",
    "Icepak": "Icepak",
    "TwinBuilder": "TwinBuilder",
    "Twin Builder": "TwinBuilder",
    "Mechanical": "Mechanical",
    "RMxprt": "Rmxprt",
}


def _select_design_class(core_mod: Any, design_type: str | None) -> Any:
    """Return the PyAEDT class matching ``design_type``, falling back to ``Hfss``."""
    cls_name = _DESIGN_CLASS_NAMES.get((design_type or "").strip(), "Hfss")
    return getattr(core_mod, cls_name, None) or core_mod.Hfss


def _open(project: str, version: str | None) -> Any:
    """Start AEDT without a window and open the project using its matching design class."""
    import ansys.aedt.core as core

    from .connectors.ansys import parse_aedt_static

    design_type: str | None = None
    try:
        static = parse_aedt_static(Path(project))
        if static and static.get("designs"):
            design_type = str(static["designs"][0].get("type") or "")
    except Exception:
        design_type = None

    app_cls = _select_design_class(core, design_type)
    return app_cls(
        project=project,
        version=version or None,
        non_graphical=True,
        new_desktop=True,
        close_on_exit=False,
    )


def read_project(project: Path, version: str | None, opener=None) -> dict[str, Any]:
    """Open the copy without a window, read what each design states, and close AEDT again."""
    app = (opener or _open)(str(project), version)
    try:
        desktop_version = getattr(getattr(app, "desktop_class", None), "aedt_version_string", None)
        report: dict[str, Any] = {
            "project": str(app.project_name),
            "aedt_version": str(desktop_version or app.aedt_version_id or ""),
            "designs": [],
        }
        for name in list(app.design_list):
            try:
                app.set_active_design(str(name))
            except Exception as exc:
                report["designs"].append(
                    {"name": str(name), "unread": [f"the design: {type(exc).__name__}: {str(exc)[:120]}"]}
                )
                continue
            report["designs"].append(read_design(app, str(name)))
        app.close_project(app.project_name, save=False)
        return report
    finally:
        try:
            app.release_desktop(close_projects=True, close_desktop=True)
        except Exception:
            pass


def read_design(app: Any, name: str) -> dict[str, Any]:
    """One design: everything PyAEDT states about it, each read on its own."""
    entry: dict[str, Any] = {"name": name, "unread": []}
    reads = (
        ("type", lambda: str(app.design_type)),
        ("solution_type", lambda: str(app.solution_type)),
        (
            "variables",
            lambda: {
                str(key): str(value.expression)[:200]
                for key, value in app.variable_manager.variables.items()
            },
        ),
        ("setups", lambda: {str(setup): _names(sweeps) for setup, sweeps in app.setup_sweeps_names.items()}),
        ("excitations", lambda: _names(app.excitation_names)),
        ("boundaries", lambda: _names(app.boundaries)),
        (
            "objects",
            lambda: {str(obj): str(app.modeler[obj].material_name) for obj in _names(app.modeler.object_names)},
        ),
        ("reports", lambda: _names(app.post.all_report_names)),
        ("optimizations", lambda: _names(list(app.optimizations.design_setups))),
        ("mesh_operations", lambda: _names(list(app.mesh.meshoperations))),
    )
    for target, call in reads:
        try:
            entry[target] = call()
        except Exception as exc:
            entry["unread"].append(f"{target}: {type(exc).__name__}: {str(exc)[:120]}")
    return entry


def _names(sequence: Any) -> list[str]:
    return [str(item) for item in list(sequence)][:MAX_LIST]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ansys-probe")
    parser.add_argument("project")
    parser.add_argument("--out", required=True)
    parser.add_argument("--version", default="")
    args = parser.parse_args(argv)
    try:
        report = read_project(Path(args.project), args.version or None)
    except Exception as exc:
        report = {"project": Path(args.project).stem, "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if "error" not in report else 2


if __name__ == "__main__":
    sys.exit(main())
