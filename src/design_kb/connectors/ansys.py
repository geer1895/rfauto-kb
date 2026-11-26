"""Ansys Electronics Desktop projects: registered by default, read through AEDT when asked.

An ``.aedt`` file is a binary project. Nothing in it can be read without Ansys
Electronics Desktop, so by default a project is registered, and that is all.

When ``ansys_read`` is on in the ingest settings and PyAEDT is installed, the
project is read properly, on a copy: the copy is made in the library's scratch
folder (with its results folder when there is one), AEDT is started without a
window on that copy, every design reports what it states, and AEDT is closed.
The source file is only ever opened for reading.

Starting AEDT is slow, so the reading runs in a process of its own
(``design_kb.ansys_probe``) under a time limit. When the limit passes, that
process is stopped and the project is recorded as not read, with the reason.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Iterable
from importlib import import_module
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft, catalog_fields

MAX_ARCHIVE_MEMBERS = 2000
MAX_MEMBER_MB = 1024


def library():
    try:
        return import_module("ansys.aedt.core")
    except ImportError:
        try:
            return import_module("pyaedt")
        except ImportError:
            return None


def run_probe(project_copy, out_json, *, version: str, timeout_s: int, cwd) -> dict[str, Any]:
    """Read the copy in a process of its own. Raises ``TimeoutError`` when AEDT takes too long.

    The process runs in ``cwd``, the scratch folder: AEDT drops a ``batch.log``
    (with the machine's name and the user's on it) into whatever folder it was
    started from, and that must not be the user's own working folder.
    """
    command = [sys.executable, "-m", "design_kb.ansys_probe", str(project_copy), "--out", str(out_json),
               "--version", version]
    process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=str(cwd))
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _stop(process)
        raise TimeoutError(f"AEDT did not finish reading the copy within {timeout_s} s") from None
    try:
        return json.loads(out_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"the probe wrote no result ({type(exc).__name__})") from exc


def _stop(process: subprocess.Popen) -> None:
    """End the probe and whatever it started: AEDT runs as a child of it."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        process.kill()


class AnsysConnector:
    id = "ansys"
    version = "2"
    extensions = ("aedt", "aedtz")
    optional = ("pyaedt", "ansys.aedt.core")  # the ansys extra
    settings = ("ansys_read", "ansys_version")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        reason = None
        if not ctx.settings.get("ansys_read"):
            reason = "read through AEDT only when ansys_read is on in the ingest settings"
        elif library() is None:
            reason = "PyAEDT is not installed (pip install design-kb[ansys])"
        if reason:
            draft = catalog_draft(rec)
            draft.fields["note"] = reason
            yield draft
            return

        limit = int(ctx.settings.get("ansys_copy_mb", 500)) << 20
        try:
            copied, why_not = _copy(rec, ctx.work_dir, limit)
        except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
            copied, why_not = None, f"could not be copied for reading: {type(exc).__name__}: {str(exc)[:160]}"
        if copied is None:
            draft = catalog_draft(rec)
            draft.fields["note"] = why_not
            yield draft
            return
        result_path = ctx.work_dir / "ansys_probe.json"
        try:
            result = run_probe(copied, result_path, version=str(ctx.settings.get("ansys_version") or ""),
                               timeout_s=int(ctx.settings.get("ansys_timeout_s", 900)), cwd=ctx.work_dir)
        except TimeoutError as exc:
            result = {"project": copied.stem, "error": f"timeout: {exc}"}
        except (OSError, RuntimeError) as exc:
            result = {"project": copied.stem, "error": f"{type(exc).__name__}: {exc}"}
        yield from _drafts(ctx, result, copied.name)


def _copy(rec, work, limit: int) -> tuple[Any, str | None]:
    """A copy of the project in the scratch folder, with its results folder when it is small enough.

    Returns ``(path, None)``, or ``(None, reason)`` when the copy was not made.
    """
    source = rec.path
    if rec.ext == "aedtz":
        with zipfile.ZipFile(source) as box:
            members = [info for info in box.infolist() if not info.is_dir()]
            if len(members) > MAX_ARCHIVE_MEMBERS or any(m.file_size > MAX_MEMBER_MB << 20 for m in members):
                return None, "the archive is too large to unpack for reading: registered, not parsed"
            for info in members:
                target = (work / info.filename).resolve()
                if work.resolve() not in target.parents:
                    return None, "the archive holds a path outside itself: registered, not parsed"
            unpacked = work / "unpacked"
            unpacked.mkdir(parents=True, exist_ok=True)
            for info in members:
                if not _unpack_member(box, info, unpacked / info.filename):
                    continue  # a member that is not what the archive says it is: skipped
        found = sorted(unpacked.rglob("*.aedt"))
        if not found:
            return None, "the archive holds no .aedt project: registered, not parsed"
        return found[0], None
    results = source.with_name(source.stem + ".aedtresults")
    size = source.stat().st_size + (sum(p.stat().st_size for p in results.rglob("*") if p.is_file())
                                    if results.is_dir() else 0)
    if size > limit:
        return None, f"the project with its results is larger than {limit >> 20} MB: registered, not parsed"
    work.mkdir(parents=True, exist_ok=True)
    target = work / source.name
    shutil.copy2(source, target)
    if results.is_dir():
        shutil.copytree(results, work / results.name)
    return target, None


def _unpack_member(box: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> bool:
    """Unpack one member inside the scratch folder, believing its size only so far.

    A stream that runs past the size the archive claims gets the partial file
    removed and ``False`` said, so a small ``.aedtz`` cannot unpack into
    gigabytes of scratch. Returns True when the member was copied whole.
    """
    written = 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with box.open(info) as stream, open(target, "wb") as sink:
            while True:
                block = stream.read(min(1 << 20, info.file_size - written + 1))
                if not block:
                    return True
                sink.write(block)
                written += len(block)
                if written > info.file_size:
                    break
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError):
        written = info.file_size + 1  # an unreadable member is not one to trust either
    if written > info.file_size:
        target.unlink(missing_ok=True)
        return False
    return True


def _drafts(ctx: ExtractContext, result: dict[str, Any], copied_name: str) -> Iterable[AssetDraft]:
    rec = ctx.file
    base = catalog_fields(rec)
    if "error" in result:
        draft = catalog_draft(rec)
        draft.fields["note"] = f"not read: {str(result['error'])[:300]}"
        yield draft
        return
    designs = result.get("designs") or []
    unread = {design["name"]: design["unread"] for design in designs if design.get("unread")}
    yield AssetDraft(
        kind="em_project", title=f"{rec.name} ({result.get('project', '')})", locator="root",
        text=" ".join([rec.name, str(result.get("project", "")), *(design["name"] for design in designs)]),
        fields={**base, "project": result.get("project"), "aedt_version": result.get("aedt_version"),
                "n_designs": len(designs), "read_from": "a copy, through AEDT", "unread": unread},
        tags=["em_project", "aedt"], level=Level.TOOL, method="tool",
        evidence={"tool": "AEDT " + str(result.get("aedt_version", "")), "copied_as": copied_name},
    )
    for design in designs:
        objects = design.get("objects") or {}
        fields = {key: value for key, value in design.items() if key not in ("objects", "unread")}
        fields.update({**base, "design": design["name"], "materials": sorted(set(objects.values())),
                       "n_objects": len(objects)})
        variables = design.get("variables") or {}
        setups = design.get("setups") or {}
        yield AssetDraft(
            kind="design", title=f"{rec.name} > {design['name']}", locator=f"design:{design['name']}",
            text=" ".join([
                design["name"], str(design.get("type", "")), str(design.get("solution_type", "")),
                *(f"{name} = {value}" for name, value in variables.items()),
                *(design.get("excitations") or []), *(design.get("boundaries") or []),
                *(f"{setup}: {', '.join(sweeps)}" for setup, sweeps in setups.items()),
                *(f"{name}: {material}" for name, material in objects.items()),
            ]),
            fields=fields, tags=["design", "aedt"], level=Level.TOOL, method="tool",
            evidence={"tool": "AEDT " + str(result.get("aedt_version", "")), "unread": design.get("unread") or []},
            parent="root",
        )
