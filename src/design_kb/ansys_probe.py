"""Read an Ansys Electronics Desktop project through PyAEDT. A script, run in a process of its own.

    python -m design_kb.ansys_probe <copy of the project> --out <result.json> [--version 2025.1]

The connector (``design_kb.connectors.ansys``) copies a project into the
library's scratch folder and starts this script on the copy, with a time limit.
Starting AEDT takes minutes and has its own idea of when it is done, so it is
kept away from the process that is scanning.

Every read below is tried on its own. What AEDT would not tell is written down
under ``unread``; nothing is filled in by guessing. The names are the ones of
AEDT's own scripting interface, called through PyAEDT; they were stable across
releases long before this file existed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def read_project(project: Path, version: str | None) -> dict[str, Any]:
    """Open the copy without a window, read what each design states, and close AEDT again."""
    from ansys.aedt.core import Hfss

    app = Hfss(project=str(project), version=version or None, non_graphical=True, new_desktop=True,
               close_on_exit=False)
    try:
        desktop = app.odesktop
        opened = desktop.GetActiveProject()
        report: dict[str, Any] = {
            "project": str(opened.GetName()), "aedt_version": str(app.aedt_version_string), "designs": [],
        }
        for design in list(opened.GetTopDesignList()):
            report["designs"].append(_read_design(design))
        app.close_project(report["project"], save=False)
        return report
    finally:
        try:
            app.release_desktop(close_projects=True, close_desktop=True)
        except Exception:
            pass


def _read_design(design: Any) -> dict[str, Any]:
    """One design: everything from its scripting object, each read on its own."""
    entry: dict[str, Any] = {"name": str(design.GetName()), "unread": []}
    reads = (
        ("type", lambda: str(design.GetDesignType())),
        ("solution_type", lambda: str(design.GetSolutionType())),
        ("variables", lambda: {str(name): str(design.GetVariableValue(name))[:200]
                               for name in _names(design.GetVariables())}),
        ("setups", lambda: {str(setup): _names(design.GetSweeps(setup)) for setup in _names(design.GetSetups())}),
        ("excitations", lambda: _names(design.GetExcitations())),
        ("boundaries", lambda: _names(design.GetBoundaries())),
        ("optimetrics", lambda: _names(design.GetModule("Optimetrics").GetSetupList())),
        ("mesh_setups", lambda: _names(design.SetActiveModule("MeshSetup").GetSetupList())),
        ("reports", lambda: _names(design.GetModule("ReportSetup").GetAllReportNames())),
        ("objects", lambda: _objects(design)),
    )
    for target, call in reads:
        try:
            entry[target] = call()
        except Exception as exc:
            entry["unread"].append(f"{target}: {type(exc).__name__}: {str(exc)[:120]}")
    return entry


def _names(sequence: Any) -> list[str]:
    return [str(item) for item in list(sequence)][:2000]


def _objects(design: Any) -> dict[str, str]:
    """The model's objects and the material each one is given."""
    editor = design.SetActiveEditor("3D Modeler")
    materials = {}
    for name in _names(editor.GetMatchedObjectName("*"))[:2000]:
        try:
            materials[name] = str(editor.GetPropertyValue("Geometry3DAttributeTab", name, "Material"))
        except Exception:
            materials[name] = ""
    return materials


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
