"""A write guard for other processes; see ``sitecustomize.py`` next to this file.

Put this package's folder on a Python process's ``PYTHONPATH`` and the guard in
``sitecustomize.py`` loads before anything else runs. ``guarded_command()``
builds such a command line.
"""

from __future__ import annotations

import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def guarded_command(
    command: list[str],
    protected: list[str],
    *,
    allowed: list[str] | None = None,
    log: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Wrap a command so the process it starts cannot write into ``protected``.

    Returns ``(command, environment additions)``. ``-B`` is added when the
    command starts with a Python interpreter, so bytecode caches stay off.
    Any existing ``PYTHONPATH`` entries are preserved after this package's folder.
    """
    here_str = str(HERE)
    existing = [
        part for part in os.environ.get("PYTHONPATH", "").split(os.pathsep)
        if part and part != here_str
    ]
    pythonpath = os.pathsep.join([here_str, *existing])
    env = {
        "PYTHONPATH": pythonpath,
        "DKB_GUARD_PATHS": os.pathsep.join(str(Path(item).resolve()) for item in protected),
        "DKB_GUARD_ALLOW": os.pathsep.join(str(Path(item).resolve()) for item in (allowed or [])),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if log:
        env["DKB_GUARD_LOG"] = str(Path(log).resolve())
    command = list(command)
    if command and Path(command[0]).stem.lower().startswith("python") and "-B" not in command:
        command.insert(1, "-B")
    return command, env


__all__ = ["HERE", "guarded_command"]
