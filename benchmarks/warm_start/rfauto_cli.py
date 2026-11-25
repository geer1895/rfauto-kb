"""Drive rfauto's command line from the benchmark: guarded, from a scratch folder.

rfauto is run as a separate process, from its own interpreter, exactly as a
user would run it. Nothing here imports rfauto. Two safeguards travel with
every call:

- The working directory is a scratch folder, so run folders and caches that
  rfauto creates relative to it land there.
- The write guard is loaded into the rfauto process, so it cannot leave
  anything behind in its own repository.

Each call can have a scratch folder of its own (``where``). That keeps runs
apart: in one shared folder rfauto lets a later study reuse the evaluations
an earlier one cached, and a warm start is not a fresh run any more.

Every method returns the parsed ``--json`` envelope and, where a run was
produced, the folder rfauto wrote it to.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from design_kb.process_guard import guarded_command

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class RfautoError(RuntimeError):
    def __init__(self, message: str, envelope: dict[str, Any] | None, output: str) -> None:
        super().__init__(message)
        self.envelope = envelope
        self.output = output


@dataclass
class Call:
    argv: list[str]
    seconds: float
    envelope: dict[str, Any] | None
    output: str
    run_dir: Path | None = None
    refusals: list[str] = field(default_factory=list)


class RfautoCLI:
    def __init__(
        self,
        python: str | Path,
        workdir: str | Path,
        *,
        protected: list[str],
        module: str = "rfauto.cli.main",
        allowed: list[str] | None = None,
    ) -> None:
        self.python = str(python)
        self.workdir = Path(workdir)
        self.protected = list(protected)
        self.module = module
        self.allowed = list(allowed or [])
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.guard_log = self.workdir / "write_guard.log"
        self.calls: list[Call] = []

    def _run(self, args: list[str], *, expect_json: bool = True, where: str = "") -> Call:
        workdir = self.workdir / where if where else self.workdir
        workdir.mkdir(parents=True, exist_ok=True)
        command = [self.python, "-m", self.module, *args]
        command, extra = guarded_command(
            command, self.protected, allowed=self.allowed + [str(workdir)], log=self.guard_log
        )
        env = {key: value for key, value in os.environ.items() if not key.endswith("_CACHE_DIR")}
        env.update(extra)
        env["PYTHONUTF8"] = "1"
        env["TTY_COMPATIBLE"] = "0"  # no ANSI sequences in JSON output
        env.setdefault("OPENBLAS_NUM_THREADS", "1")
        refused_before = len(_refusals(self.guard_log))
        started = time.perf_counter()
        proc = subprocess.run(
            command, cwd=workdir, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        seconds = time.perf_counter() - started
        output = _ANSI.sub("", (proc.stdout or "") + (proc.stderr or ""))
        envelope = _envelope(proc.stdout) if expect_json else None
        refusals = _refusals(self.guard_log)[refused_before:]  # only what this call tried
        call = Call(command, seconds, envelope, output, _run_dir_of(envelope, workdir), refusals)
        self.calls.append(call)
        if proc.returncode != 0 or (expect_json and envelope is not None and not envelope.get("ok", True)):
            raise RfautoError(
                f"rfauto {' '.join(args)} failed with exit code {proc.returncode}", envelope, output
            )
        if refusals:
            # The guard did its job, and that is news: something tried to write
            # where it must not. Refused writes to the repository are a bug to
            # look at, not something to run the benchmark on top of.
            raise RfautoError(
                f"rfauto {' '.join(args)} tried to write into a protected folder "
                f"{len(refusals)} time(s); see {self.guard_log}", envelope, output,
            )
        return call

    # ---------------------------------------------------------------- commands
    def validate(self, recipe: str | Path, *, where: str = "") -> Call:
        return self._run(["validate", str(recipe)], expect_json=False, where=where)

    def run(self, recipe: str | Path, *, adapter: str = "fake", where: str = "") -> Call:
        """One evaluation of the recipe as written."""
        return self._run(["run", str(recipe), "--adapter", adapter, "--json"], where=where)

    def tune(
        self, recipe: str | Path, *, adapter: str = "fake", max_trials: int, study: str,
        seed: int | None = None, where: str = "",
    ) -> Call:
        args = [
            "tune", str(recipe), "--adapter", adapter, "--max-trials", str(max_trials),
            "--study-name", study, "--json",
        ]
        if seed is not None:
            args += ["--seed", str(seed)]
        return self._run(args, where=where)

    def materialize(self, name: str, runs: list[str], *, where: str = "") -> Call:
        """Turn run folders into a dataset. It goes where warm-start looks for it."""
        return self._run([
            "datasets", "materialize", "--name", name, "--runs", ",".join(runs),
            "--no-registry-sync", "--json",
        ], where=where)

    def warm_start(
        self, dataset: str, recipe: str | Path, *, adapter: str = "fake",
        max_trials: int, study: str, model: str, where: str = "",
    ) -> Call:
        return self._run([
            "warm-start", dataset, str(recipe), "--model", model, "--adapter", adapter,
            "--max-trials", str(max_trials), "--study-name", study, "--limit", "5000", "--json",
        ], where=where)

    def evaluate(self, recipe_text: str, name: str, *, adapter: str = "fake", where: str = "") -> Call:
        """Evaluate one recipe (one parameter point); the recipe file is kept."""
        folder = self.workdir / where / "points" if where else self.workdir / "points"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}.yaml"
        path.write_text(recipe_text, encoding="utf-8")
        return self._run(["run", str(path), "--adapter", adapter, "--json"], where=where)


def _envelope(stdout: str) -> dict[str, Any] | None:
    """The last JSON object rfauto printed (it may print progress first)."""
    text = stdout.strip()
    start = text.find("{")
    while start >= 0:
        try:
            return json.loads(text[start:])
        except ValueError:
            start = text.find("{", start + 1)
    return None


def _run_dir_of(envelope: dict[str, Any] | None, workdir: Path) -> Path | None:
    """The folder of the run a call produced, named in its envelope."""
    envelope = envelope or {}
    run_id = envelope.get("run_id")
    if isinstance(run_id, str) and run_id:
        candidate = workdir / "runs" / run_id
        if candidate.is_dir():
            return candidate
    return None


def _refusals(log: Path) -> list[str]:
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()] if log.is_file() else []


def trials_of(run_dir: Path) -> list[dict[str, Any]]:
    """The evaluated points of a tuning run, in trial order, as rfauto recorded them."""
    folder = run_dir / "trials"
    points = []
    if folder.is_dir():
        for path in folder.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict):
                points.append(payload)
    points.sort(key=lambda point: point.get("trial_number", 0))
    return points


def run_meta(run_dir: Path | None) -> dict[str, Any]:
    """What rfauto wrote about a run in its ``meta.json``; empty if there is none."""
    path = run_dir / "meta.json" if run_dir else None
    if path and path.is_file():
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return meta if isinstance(meta, dict) else {}
    return {}


def point_key(params: dict[str, Any]) -> tuple[float, ...] | None:
    """A parameter vector as a comparable key, or None if it is not all numbers."""
    if not any(isinstance(value, bool) for value in params.values()):
        try:
            return tuple(round(float(params[name]), 12) for name in sorted(params))
        except (TypeError, ValueError, AttributeError):
            pass
    return None


def start_check(run_dir: Path | None, offered: list[dict[str, Any]]) -> dict[str, Any]:
    """What did a warm-started run make of the points it was given?

    The tool decides what it takes from a warm start and in which order it
    evaluates it. This reads what the run recorded:

    ``taken``
        How many of the offered points are among its trials.
    ``first``
        Those are its first trials: nothing was evaluated before them.
    ``costs``
        The cost the run recorded for each offered point, in the order offered;
        None where the point was not taken or has no cost.
    ``max_cost_difference``
        How far the recorded costs are from the offered ones, at most.
    ``costs_equal``
        Every point was taken and every cost came back as offered.
    """
    trials = trials_of(run_dir) if run_dir else []
    wanted = {point_key(point["params"]): index for index, point in enumerate(offered)}
    wanted.pop(None, None)
    costs: list[float | None] = [None] * len(offered)
    positions: list[int] = []
    for position, trial in enumerate(trials):
        params = trial.get("params")
        index = wanted.get(point_key(params)) if isinstance(params, dict) else None
        if index is None or costs[index] is not None:
            continue
        positions.append(position)
        costs[index] = float(trial["cost"]) if _number(trial.get("cost")) else None
    taken = len(positions)
    differences = [
        abs(recorded - float(point["cost"]))
        for recorded, point in zip(costs, offered, strict=True)
        if recorded is not None
    ]
    largest = max(differences, default=0.0)
    return {
        "offered": len(offered), "taken": taken,
        "first": taken > 0 and max(positions) < taken,
        "costs": costs,
        "max_cost_difference": largest,
        "costs_equal": bool(offered) and taken == len(offered) and len(differences) == taken and largest < 1e-9,
    }


def repository_head(root: Path) -> str | None:
    """The commit a repository is at, read from its ``.git`` folder.

    No git command is run: the repository is only read. What the tool writes
    into a run's ``git_sha`` is the head of whichever repository surrounds the
    working folder, so a run started from elsewhere records the wrong one.
    Uncommitted edits are not visible this way.
    """
    git = root / ".git"
    try:
        if git.is_file():  # a linked worktree: the file names the real folder
            first = git.read_text(encoding="utf-8").strip()
            if not first.startswith("gitdir:"):
                return None
            git = Path(first.split(":", 1)[1].strip())
            if not git.is_absolute():
                git = root / git
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head if head else None
        name = head[5:].strip()
        ref = git / name
        if ref.is_file():
            return ref.read_text(encoding="utf-8").strip() or None
        packed = git / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0] != "<<" and parts[1] == name:
                    return parts[0]
    except OSError:
        pass
    return None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
