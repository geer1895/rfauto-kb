"""Ansys Electronics Desktop projects: static L1 text parsing, optional L2 PyAEDT read.

Modern ``.aedt`` project files are structured ASCII/UTF-8 text delimited by
``$begin '...'`` / ``$end '...'`` blocks. Without any AEDT license or runtime,
:func:`parse_aedt_static` extracts Level 1 structure: project name, design list
and solver types (HFSS, Maxwell, Q3D, Circuit, Icepak, TwinBuilder), design and
project variables with their raw expressions, material names, ports/boundaries,
and analysis setups/sweeps.

Binary (older OLE/compound) or unreadable projects fall back cleanly to a
catalog record. When ``ansys_read`` is enabled in ingest settings and PyAEDT is
installed, the project is read through AEDT on a scratch copy in an isolated
subprocess (``design_kb.ansys_probe``) for Level 2 tool metadata.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import zipfile
from collections.abc import Iterable
from importlib import import_module
from pathlib import Path, PurePosixPath
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .archive import _decode_zip_member_name
from .catalog import catalog_draft, catalog_fields

MAX_ARCHIVE_MEMBERS = 2000
MAX_MEMBER_MB = 1024
STATIC_MAX_MB = 128
STATIC_MAX_ITEMS = 2000

_DESIGN_TYPES = {
    "HFSSModel": "HFSS",
    "HFSS3DLayoutDesign": "HFSS 3D Layout",
    "Maxwell3DModel": "Maxwell 3D",
    "Maxwell2DModel": "Maxwell 2D",
    "Q3DModel": "Q3D Extractor",
    "2DExtractorDesign": "2D Extractor",
    "CircuitDesign": "Circuit",
    "NexximCircuit": "Circuit",
    "IcepakModel": "Icepak",
    "TwinBuilder": "TwinBuilder",
    "SimplorerCircuit": "TwinBuilder",
    "RMxprtSolution": "RMxprt",
    "MechanicalDesign": "Mechanical",
}
_DESIGN_TYPE_PROVENANCE: dict[str, tuple[str, str]] = {
    "HFSS": ("hfss", "em_3d"),
    "HFSS 3D Layout": ("hfss", "em_3d"),
    "Q3D Extractor": ("q3d", "em_3d"),
    "Maxwell 3D": ("maxwell", "em_3d"),
}


def _design_provenance_fields(design_type: Any) -> dict[str, Any]:
    """Derive deterministic solver/fidelity metadata for unambiguous 3D EM design types.

    Never sets ``contract_verified`` or ``real_solver`` (seven-state separation).
    """
    mapped = _DESIGN_TYPE_PROVENANCE.get(str(design_type or "").strip())
    if mapped is None:
        return {}
    solver, tier = mapped
    return {
        "solver": solver,
        "fidelity_tier": tier,
        "fidelity_derived": True,
        "derived": True,
    }

_BEGIN_RE = re.compile(r"^\s*\$begin\s+'([^']+)'\s*$")
_END_RE = re.compile(r"^\s*\$end\s+'([^']+)'\s*$")
_NAME_RE = re.compile(r"^\s*Name\s*=\s*'([^']*)'\s*$")
_SOLUTION_TYPE_RE = re.compile(r"^\s*(?:SolutionType|DesignType)\s*=\s*'([^']*)'\s*$")
_BOUND_TYPE_RE = re.compile(r"^\s*BoundType\s*=\s*'([^']*)'\s*$")
_VAR_PROP_RE = re.compile(
    r"VariableProp\s*\(\s*'([^']+)'\s*,\s*'[^']*'\s*,\s*'[^']*'\s*,\s*'([^']*)'"
)
_VAR_SIMPLE_RE = re.compile(r"^\s*([A-Za-z_$][\w$]*)\s*=\s*'([^']*)'\s*$")
_VERSION_RE = re.compile(r"^\s*(?:FileVersion|ProductVersion|Version)\s*=\s*'([^']*)'\s*$")
_MAX_DELTA_S_RE = re.compile(r"^\s*MaxDeltaS\s*=\s*'?([0-9eE.+\-]+)'?\s*$")
_ADAPTIVE_FREQ_RE = re.compile(r"^\s*(?:AdaptiveFreq|Frequency)\s*=\s*'?([^']*?)'?\s*$", re.IGNORECASE)
_MAX_PASSES_RE = re.compile(r"^\s*MaximumPasses\s*=\s*'?(\d+)'?\s*$", re.IGNORECASE)
_RANGE_KV_RE = re.compile(r"^\s*(RangeStart|RangeEnd|RangeCount|RangeStep|Type)\s*=\s*'?([^']*?)'?\s*$")
_LAYER_KV_RE = re.compile(
    r"^\s*(Name|Material|Thickness|LayerType|Type|Permittivity|permittivity)\s*=\s*'?([^']*?)'?\s*$"
)
_PORT_WORDS = ("port", "terminal", "excitation", "waveport", "lumpedport", "floquet")


def library():
    try:
        return import_module("ansys.aedt.core")
    except ImportError:
        try:
            return import_module("pyaedt")
        except ImportError:
            return None


def _parse_aedt_text(lines: Iterable[str], *, fallback_project: str = "") -> dict[str, Any] | None:
    """Stream-parse ``$begin '...'`` / ``$end '...'`` blocks from an ``.aedt`` text."""
    stack: list[str] = []
    saw_project = False
    project_name = ""
    aedt_version = ""
    project_vars: dict[str, str] = {}
    materials: list[str] = []
    materials_seen: set[str] = set()
    designs: list[dict[str, Any]] = []
    material_properties: dict[str, dict[str, float]] = {}
    current_material: str | None = None
    mat_prop_re = re.compile(
        r"^\s*(permittivity|dielectric_loss_tangent|conductivity)\s*=\s*['\"]?([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)['\"]?",
        re.IGNORECASE,
    )
    freq_str_re = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(GHz|MHz|kHz|Hz)?\s*$", re.IGNORECASE)

    def _freq_to_ghz(raw_f: str) -> float | None:
        m = freq_str_re.match(raw_f or "")
        if not m:
            return None
        val = float(m.group(1))
        unit = (m.group(2) or "GHz").lower()
        if unit == "hz":
            return val / 1e9
        if unit == "khz":
            return val / 1e6
        if unit == "mhz":
            return val / 1e3
        return val

    all_sweeps: list[dict[str, Any]] = []
    stackup_hints: list[dict[str, Any]] = []
    project_max_delta_s: float | str | None = None
    project_adaptive_freq_ghz: float | None = None
    project_max_passes: int | None = None

    current_design: dict[str, Any] | None = None
    design_depth = -1
    current_bound: dict[str, str] | None = None
    bound_depth = -1
    current_setup: str | None = None
    setup_depth = -1
    current_sweeps_depth = -1
    current_sweep_detail: dict[str, Any] | None = None
    sweep_detail_depth = -1
    in_materials_depth = -1
    in_stackup_depth = -1
    current_layer: dict[str, Any] | None = None
    layer_depth = -1
    in_proj_vars_depth = -1
    in_design_vars_depth = -1
    in_boundaries_depth = -1
    in_setups_depth = -1

    def _parse_num(raw_val: str) -> int | float | str:
        text = raw_val.strip()
        try:
            if "." not in text and "e" not in text.lower():
                return int(text)
            return float(text)
        except ValueError:
            return text

    def _finish_sweep() -> None:
        nonlocal current_sweep_detail
        if current_sweep_detail is None:
            return
        if len(all_sweeps) < STATIC_MAX_ITEMS:
            all_sweeps.append(dict(current_sweep_detail))
        if current_design is not None and len(current_design["sweep_details"]) < STATIC_MAX_ITEMS:
            current_design["sweep_details"].append(dict(current_sweep_detail))
        current_sweep_detail = None

    def _finish_layer() -> None:
        nonlocal current_layer
        if current_layer is None:
            return
        if current_layer.get("name") or current_layer.get("material") or current_layer.get("thickness"):
            if len(stackup_hints) < STATIC_MAX_ITEMS:
                stackup_hints.append(dict(current_layer))
            if current_design is not None and len(current_design["stackup_hints"]) < STATIC_MAX_ITEMS:
                current_design["stackup_hints"].append(dict(current_layer))
        current_layer = None

    def _finish_bound() -> None:
        nonlocal current_bound
        if current_bound is None or current_design is None:
            current_bound = None
            return
        bname = current_bound.get("name", "")
        btype = current_bound.get("type", "").lower().replace(" ", "")
        if bname:
            is_port = any(tok in btype for tok in _PORT_WORDS)
            target = current_design["excitations"] if is_port else current_design["boundaries"]
            if bname not in target and len(target) < STATIC_MAX_ITEMS:
                target.append(bname)
        current_bound = None

    for raw in lines:
        line = raw.rstrip("\r\n")
        begin_m = _BEGIN_RE.match(line)
        if begin_m:
            block = begin_m.group(1)
            stack.append(block)
            depth = len(stack)
            if block == "AnsoftProject":
                saw_project = True
            elif block == "Materials" and in_materials_depth < 0:
                in_materials_depth = depth
            elif in_materials_depth > 0 and depth == in_materials_depth + 1:
                current_material = block
                if block not in materials_seen and len(materials) < STATIC_MAX_ITEMS:
                    materials_seen.add(block)
                    materials.append(block)
            elif block in ("Stackup", "LayerStackup") and in_stackup_depth < 0:
                in_stackup_depth = depth
            elif in_stackup_depth > 0 and depth == in_stackup_depth + 1 and block in ("Layer", "DielectricLayer", "MetalLayer"):
                current_layer = {"name": ""}
                layer_depth = depth
            elif block in ("Properties", "ProjectVariableData") and current_design is None:
                in_proj_vars_depth = depth
            elif block in _DESIGN_TYPES and current_design is None:
                current_design = {
                    "name": "",
                    "type": _DESIGN_TYPES[block],
                    "solution_type": "",
                    "variables": {},
                    "excitations": [],
                    "boundaries": [],
                    "setups": {},
                    "sweep_details": [],
                    "max_delta_s": None,
                    "adaptive_freq_ghz": None,
                    "maximum_passes": None,
                    "setup_details": {},
                    "stackup_hints": [],
                }
                design_depth = depth
            elif current_design is not None:
                if (
                    block in ("DesignVariables", "VariableOrders")
                    or (block == "Properties" and depth == design_depth + 1)
                ) and in_design_vars_depth < 0:
                    in_design_vars_depth = depth
                elif block in ("Boundaries", "Excitations") and in_boundaries_depth < 0:
                    in_boundaries_depth = depth
                elif in_boundaries_depth > 0 and depth == in_boundaries_depth + 1:
                    current_bound = {"name": block, "type": ""}
                    bound_depth = depth
                elif block in ("AnalysisSetups", "SolveSetups", "SimulationSetups") and in_setups_depth < 0:
                    in_setups_depth = depth
                elif in_setups_depth > 0 and depth == in_setups_depth + 1:
                    current_setup = block
                    setup_depth = depth
                    current_design["setups"].setdefault(block, [])
                elif (
                    current_setup is not None
                    and block == "Sweeps"
                    and current_sweeps_depth < 0
                    and depth > setup_depth
                ):
                    current_sweeps_depth = depth
                elif (
                    current_setup is not None
                    and current_sweeps_depth > 0
                    and depth == current_sweeps_depth + 1
                ):
                    sweeps = current_design["setups"].setdefault(current_setup, [])
                    if block not in sweeps and len(sweeps) < STATIC_MAX_ITEMS:
                        sweeps.append(block)
                    current_sweep_detail = {"setup": current_setup, "name": block}
                    sweep_detail_depth = depth
            continue

        end_m = _END_RE.match(line)
        if end_m:
            depth = len(stack)
            if depth == layer_depth:
                _finish_layer()
                layer_depth = -1
            if depth == in_stackup_depth:
                in_stackup_depth = -1
            if depth == sweep_detail_depth:
                _finish_sweep()
                sweep_detail_depth = -1
            if depth == bound_depth:
                _finish_bound()
                bound_depth = -1
            if depth == current_sweeps_depth:
                current_sweeps_depth = -1
            if depth == setup_depth:
                current_setup = None
                setup_depth = -1
            if depth == in_setups_depth:
                in_setups_depth = -1
            if depth == in_boundaries_depth:
                in_boundaries_depth = -1
            if depth == in_design_vars_depth:
                in_design_vars_depth = -1
            if depth == in_proj_vars_depth:
                in_proj_vars_depth = -1
            if in_materials_depth > 0 and depth == in_materials_depth + 1:
                current_material = None
            if depth == in_materials_depth:
                in_materials_depth = -1
                current_material = None
            if depth == design_depth and current_design is not None:
                if not current_design["name"]:
                    current_design["name"] = f"{current_design['type']}_{len(designs) + 1}"
                if not current_design["solution_type"]:
                    current_design.pop("solution_type", None)
                designs.append(current_design)
                current_design = None
                design_depth = -1
            if stack:
                stack.pop()
            continue

        if not saw_project:
            continue

        # VariableProp(...) belongs to project vars (outside design) or design vars (not 3D object Properties)
        vp = _VAR_PROP_RE.search(line)
        if vp:
            vname, vexpr = vp.group(1), vp.group(2)[:200]
            if current_design is not None:
                if in_design_vars_depth > 0 and len(current_design["variables"]) < STATIC_MAX_ITEMS:
                    current_design["variables"][vname] = vexpr
            elif in_proj_vars_depth > 0:
                if len(project_vars) < STATIC_MAX_ITEMS:
                    project_vars[vname] = vexpr
            continue

        if current_layer is not None:
            lm = _LAYER_KV_RE.match(line)
            if lm:
                key, val = lm.group(1).lower(), lm.group(2).strip()[:120]
                if val:
                    if key == "layertype":
                        key = "type"
                    current_layer[key] = _parse_num(val) if key == "permittivity" else val
            continue

        if current_material is not None and in_materials_depth > 0:
            mm = mat_prop_re.match(line)
            if mm:
                pkey = mm.group(1).lower()
                try:
                    pval = float(mm.group(2))
                    material_properties.setdefault(current_material, {})[pkey] = pval
                except ValueError:
                    pass
                continue

        if current_sweep_detail is not None:
            rm = _RANGE_KV_RE.match(line)
            if rm:
                key, val = rm.group(1), rm.group(2).strip()[:120]
                if val:
                    if key == "RangeStart":
                        current_sweep_detail["start"] = val
                        f_ghz = _freq_to_ghz(val)
                        if f_ghz is not None:
                            current_sweep_detail["f_min_ghz"] = f_ghz
                    elif key == "RangeEnd":
                        current_sweep_detail["stop"] = val
                        f_ghz = _freq_to_ghz(val)
                        if f_ghz is not None:
                            current_sweep_detail["f_max_ghz"] = f_ghz
                    elif key == "RangeCount":
                        current_sweep_detail["count"] = _parse_num(val)
                    elif key == "RangeStep":
                        current_sweep_detail["step"] = val
                    elif key == "Type":
                        current_sweep_detail["sweep_type"] = val
            continue

        if current_bound is not None:
            if len(stack) == bound_depth:
                bt = _BOUND_TYPE_RE.match(line)
                if bt:
                    current_bound["type"] = bt.group(1)
                nm = _NAME_RE.match(line)
                if nm:
                    current_bound["name"] = nm.group(1)
            continue

        if current_design is not None:
            if current_setup is not None:
                sdetail = current_design["setup_details"].setdefault(current_setup, {})
                mds = _MAX_DELTA_S_RE.match(line)
                if mds:
                    val = _parse_num(mds.group(1))
                    sdetail.setdefault("max_delta_s", val)
                    if current_design["max_delta_s"] is None:
                        current_design["max_delta_s"] = val
                    if project_max_delta_s is None:
                        project_max_delta_s = val
                    continue
                afm = _ADAPTIVE_FREQ_RE.match(line)
                if afm and current_sweep_detail is None:
                    raw_af = afm.group(1).strip()
                    f_ghz = _freq_to_ghz(raw_af)
                    if f_ghz is not None:
                        sdetail.setdefault("adaptive_freq", raw_af)
                        sdetail.setdefault("adaptive_freq_ghz", f_ghz)
                        if current_design["adaptive_freq_ghz"] is None:
                            current_design["adaptive_freq_ghz"] = f_ghz
                        if project_adaptive_freq_ghz is None:
                            project_adaptive_freq_ghz = f_ghz
                        continue
                mpm = _MAX_PASSES_RE.match(line)
                if mpm:
                    passes = int(mpm.group(1))
                    sdetail.setdefault("maximum_passes", passes)
                    if current_design["maximum_passes"] is None:
                        current_design["maximum_passes"] = passes
                    if project_max_passes is None:
                        project_max_passes = passes
                    continue
            nm = _NAME_RE.match(line)
            if nm and len(stack) == design_depth and not current_design["name"]:
                current_design["name"] = nm.group(1)
                continue
            st = _SOLUTION_TYPE_RE.match(line)
            if st and not current_design["solution_type"]:
                current_design["solution_type"] = st.group(1)
                continue
            if in_design_vars_depth > 0 and len(stack) == in_design_vars_depth:
                vs = _VAR_SIMPLE_RE.match(line)
                if vs and vs.group(1) not in ("Name", "ID") and len(current_design["variables"]) < STATIC_MAX_ITEMS:
                    current_design["variables"][vs.group(1)] = vs.group(2)[:200]
            continue

        # Project-level metadata
        if not project_name and len(stack) == 1:
            nm = _NAME_RE.match(line)
            if nm:
                project_name = nm.group(1)
                continue
        if not aedt_version:
            vm = _VERSION_RE.match(line)
            if vm:
                aedt_version = vm.group(1)
                continue
        if in_proj_vars_depth > 0 and len(stack) == in_proj_vars_depth:
            vs = _VAR_SIMPLE_RE.match(line)
            if vs and vs.group(1).startswith("$") and len(project_vars) < STATIC_MAX_ITEMS:
                project_vars[vs.group(1)] = vs.group(2)[:200]

    if not saw_project:
        return None
    result_dict: dict[str, Any] = {
        "project": project_name or fallback_project,
        "aedt_version": aedt_version,
        "project_variables": project_vars,
        "materials": materials,
        "sweeps": all_sweeps,
        "max_delta_s": project_max_delta_s,
        "adaptive_freq_ghz": project_adaptive_freq_ghz,
        "maximum_passes": project_max_passes,
        "stackup_hints": stackup_hints,
        "designs": designs,
    }
    if material_properties:
        result_dict["material_properties"] = material_properties
    return result_dict


def _is_binary_aedt_head(head: bytes) -> bool:
    """Distinguish true binary OLE/compound .hfss files from UTF-16/UTF-32 BOM text."""
    from ..textutil import has_binary_nul

    return has_binary_nul(head)


def _decode_aedt_bytes(raw: bytes) -> str:
    """Decode .aedt/.hfss text bytes honoring BOMs, UTF-8, GB18030, and latin-1."""
    from ..textutil import decode_touchstone_bytes

    return decode_touchstone_bytes(raw)


def parse_aedt_static(path: Path, *, max_mb: int = STATIC_MAX_MB) -> dict[str, Any] | None:
    """Zero-license static L1 parser for ``.aedt`` and ``.aedtz`` files.

    Returns a structured dict with project name, version, designs, variables,
    materials, excitations/ports, boundaries, and setups/sweeps; or ``None`` if
    the file is binary, exceeds the size limit, or has no ``AnsoftProject`` block.
    """
    path = Path(path)
    ext = path.suffix.lower().lstrip(".")
    limit = max(1, int(max_mb)) << 20
    try:
        if ext == "aedtz":
            with zipfile.ZipFile(path) as box:
                members = [info for info in box.infolist() if not info.is_dir()]
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    return None
                aedt_members = [
                    (m, _decode_zip_member_name(m))
                    for m in members
                    if _decode_zip_member_name(m).lower().endswith(".aedt")
                ]
                if not aedt_members:
                    return None
                info, member_name = sorted(aedt_members, key=lambda pair: pair[1])[0]
                if not _safe_zip_name(member_name):
                    return None
                with box.open(info) as stream:
                    raw = stream.read(limit + 1)
                if len(raw) > limit or _is_binary_aedt_head(raw[:8192]):
                    return None
                text = _decode_aedt_bytes(raw)
                return _parse_aedt_text(text.splitlines(), fallback_project=Path(member_name).stem)

        if path.stat().st_size > limit:
            # Stream only up to limit bytes and stop cleanly
            with open(path, "rb") as handle:
                head = handle.read(8192)
                if _is_binary_aedt_head(head):
                    return None
                head_text = _decode_aedt_bytes(head)
                if "AnsoftProject" not in head_text:
                    return None
                handle.seek(0)
                raw = handle.read(limit)
                text = _decode_aedt_bytes(raw)
                return _parse_aedt_text(text.splitlines(), fallback_project=path.stem)

        with open(path, "rb") as handle:
            raw = handle.read()
        if _is_binary_aedt_head(raw[:8192]):
            return None
        text = _decode_aedt_bytes(raw)
        return _parse_aedt_text(text.splitlines(), fallback_project=path.stem)
    except (OSError, zipfile.BadZipFile, RuntimeError, EOFError, ValueError):
        return None


def _safe_zip_name(name: str) -> bool:
    normalized = name.replace("\\", "/")
    pure = PurePosixPath(normalized)
    return bool(
        normalized.strip("/")
        and not pure.is_absolute()
        and ".." not in pure.parts
        and not (len(normalized) >= 2 and normalized[1] == ":")
    )


def run_probe(project_copy, out_json, *, version: str, timeout_s: int, cwd) -> dict[str, Any]:
    """Read the copy in a process of its own. Raises ``TimeoutError`` when AEDT takes too long."""
    command = [
        sys.executable,
        "-m",
        "design_kb.ansys_probe",
        str(project_copy),
        "--out",
        str(out_json),
        "--version",
        version,
    ]
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(cwd),
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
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
    elif sys.platform != "win32":
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()
    else:
        process.kill()


class AnsysConnector:
    id = "ansys"
    version = "3"
    extensions = ("aedt", "aedtz", "hfss")
    optional = ("pyaedt", "ansys.aedt.core")  # the ansys extra
    settings = ("ansys_read", "ansys_version")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        from ..config import _coerce_bool

        raw_use_aedt = ctx.settings.get("ansys_read", False)
        use_aedt = False if raw_use_aedt is None else _coerce_bool("ingest.ansys_read", raw_use_aedt)
        if use_aedt and library() is not None:
            limit = int(ctx.settings.get("ansys_copy_mb", 500)) << 20
            try:
                copied, why_not = _copy(rec, ctx.work_dir, limit)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                copied, why_not = (
                    None,
                    f"could not be copied for reading: {type(exc).__name__}: {str(exc)[:160]}",
                )
            if copied is None:
                draft = catalog_draft(rec)
                draft.fields["note"] = why_not
                yield draft
                return
            result_path = ctx.work_dir / "ansys_probe.json"
            try:
                result = run_probe(
                    copied,
                    result_path,
                    version=str(ctx.settings.get("ansys_version") or ""),
                    timeout_s=int(ctx.settings.get("ansys_timeout_s", 900)),
                    cwd=ctx.work_dir,
                )
            except TimeoutError as exc:
                result = {"project": copied.stem, "error": f"timeout: {exc}"}
            except (OSError, RuntimeError) as exc:
                result = {"project": copied.stem, "error": f"{type(exc).__name__}: {exc}"}
            yield from _drafts(ctx, result, copied.name)
            return

        # Zero-license static L1 parse attempt before falling back to catalog entry
        parsed = parse_aedt_static(rec.path, max_mb=int(ctx.settings.get("ansys_static_max_mb", STATIC_MAX_MB)))
        if parsed is not None:
            yield from _static_drafts(ctx, parsed)
            return

        if not use_aedt:
            reason = "read through AEDT only when ansys_read is on in the ingest settings"
        else:
            reason = 'PyAEDT is not installed (pip install -e ".[ansys]")'
        draft = catalog_draft(rec)
        draft.fields["note"] = reason
        yield draft


def _copy(rec, work, limit: int) -> tuple[Any, str | None]:
    """A copy of the project in the scratch folder, with its results folder when it is small enough."""
    source = rec.path
    if rec.ext == "aedtz":
        with zipfile.ZipFile(source) as box:
            members = [info for info in box.infolist() if not info.is_dir()]
            total_declared = sum(max(0, m.file_size) for m in members)
            if (
                len(members) > MAX_ARCHIVE_MEMBERS
                or any(m.file_size > MAX_MEMBER_MB << 20 for m in members)
                or total_declared > limit
            ):
                return None, "the archive is too large to unpack for reading: registered, not parsed"
            decoded_members: list[tuple[zipfile.ZipInfo, str]] = []
            for info in members:
                member_name = _decode_zip_member_name(info)
                if not _safe_zip_name(member_name):
                    return None, "the archive holds a path outside itself: registered, not parsed"
                target = (work / member_name).resolve()
                if work.resolve() not in target.parents:
                    return None, "the archive holds a path outside itself: registered, not parsed"
                decoded_members.append((info, member_name))
            unpacked = work / "unpacked"
            unpacked.mkdir(parents=True, exist_ok=True)
            total_written = 0
            for info, member_name in decoded_members:
                dest = unpacked / member_name
                if not _unpack_member(box, info, dest):
                    continue
                try:
                    total_written += dest.stat().st_size
                except OSError:
                    pass
                if total_written > limit:
                    shutil.rmtree(unpacked, ignore_errors=True)
                    return None, "the archive is too large to unpack for reading: registered, not parsed"
        found = sorted(unpacked.rglob("*.aedt"))
        if not found:
            return None, "the archive holds no .aedt project: registered, not parsed"
        return found[0], None
    results = source.with_name(source.stem + ".aedtresults")
    size = source.stat().st_size + (
        sum(p.stat().st_size for p in results.rglob("*") if p.is_file()) if results.is_dir() else 0
    )
    if size > limit:
        return None, f"the project with its results is larger than {limit >> 20} MB: registered, not parsed"
    work.mkdir(parents=True, exist_ok=True)
    target = work / source.name
    shutil.copy2(source, target)
    if results.is_dir():
        shutil.copytree(results, work / results.name)
    return target, None


def _unpack_member(box: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> bool:
    """Unpack one member inside the scratch folder, believing its size only so far."""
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
        written = info.file_size + 1
    if written > info.file_size:
        target.unlink(missing_ok=True)
        return False
    return True


def _static_drafts(ctx: ExtractContext, parsed: dict[str, Any]) -> Iterable[AssetDraft]:
    """Emit Level 1 (PARSED) drafts from the static zero-license `.aedt` text parser."""
    rec = ctx.file
    base = catalog_fields(rec)
    designs = parsed.get("designs") or []
    materials = parsed.get("materials") or []
    proj_vars = parsed.get("project_variables") or {}
    proj_sweeps = parsed.get("sweeps") or []
    proj_max_delta_s = parsed.get("max_delta_s")
    proj_stackup = parsed.get("stackup_hints") or []
    root_text = " ".join(
        [
            rec.name,
            str(parsed.get("project", "")),
            *(d["name"] for d in designs),
            *(d["type"] for d in designs),
            *materials,
            *(f"{k} = {v}" for k, v in proj_vars.items()),
            *(f"{s.get('name', '')} {s.get('start', '')}-{s.get('stop', '')}" for s in proj_sweeps),
            *(str(h.get("material") or h.get("name") or "") for h in proj_stackup),
        ]
    )
    yield AssetDraft(
        kind="em_project",
        title=f"{rec.name} ({parsed.get('project', '')})",
        locator="root",
        text=root_text,
        fields={
            **base,
            "project": parsed.get("project"),
            "aedt_version": parsed.get("aedt_version") or None,
            "n_designs": len(designs),
            "materials": materials,
            "project_variables": proj_vars,
            **({"sweeps": proj_sweeps} if proj_sweeps else {}),
            **({"max_delta_s": proj_max_delta_s} if proj_max_delta_s is not None else {}),
            **({"stackup_hints": proj_stackup} if proj_stackup else {}),
            "read_from": "static text parse (no AEDT runtime)",
            "note": "parsed statically without AEDT; enable ansys_read with PyAEDT for L2 geometry/results",
        },
        tags=["em_project", "aedt", "static"],
        level=Level.PARSED,
        method="deterministic",
        evidence={"text_sha256": text_hash(root_text), "parser": "aedt_static"},
    )
    seen: dict[str, int] = {}
    for design in designs:
        raw_name = str(design["name"])
        seen[raw_name] = seen.get(raw_name, 0) + 1
        locator = f"design:{raw_name}" if seen[raw_name] == 1 else f"design:{raw_name}#{seen[raw_name]}"
        variables = design.get("variables") or {}
        excitations = design.get("excitations") or []
        boundaries = design.get("boundaries") or []
        setups = design.get("setups") or {}
        sweep_details = design.get("sweep_details") or []
        max_delta_s = design.get("max_delta_s")
        stackup_hints = design.get("stackup_hints") or []
        text = " ".join(
            [
                raw_name,
                str(design.get("type", "")),
                str(design.get("solution_type", "")),
                *(f"{k} = {v}" for k, v in variables.items()),
                *excitations,
                *boundaries,
                *(f"{s}: {', '.join(sw)}" for s, sw in setups.items()),
                *materials,
            ]
        )
        yield AssetDraft(
            kind="design",
            title=f"{rec.name} > {raw_name}",
            locator=locator,
            text=text,
            fields={
                **base,
                "design": raw_name,
                "type": design.get("type"),
                **_design_provenance_fields(design.get("type")),
                **({"solution_type": design["solution_type"]} if design.get("solution_type") else {}),
                "variables": variables,
                "excitations": excitations,
                "boundaries": boundaries,
                "setups": setups,
                **({"sweep_details": sweep_details} if sweep_details else {}),
                **({"max_delta_s": max_delta_s} if max_delta_s is not None else {}),
                **({"stackup_hints": stackup_hints} if stackup_hints else {}),
                "materials": materials,
            },
            tags=["design", "aedt", "static"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(text), "parser": "aedt_static"},
            parent="root",
        )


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
        kind="em_project",
        title=f"{rec.name} ({result.get('project', '')})",
        locator="root",
        text=" ".join([rec.name, str(result.get("project", "")), *(design["name"] for design in designs)]),
        fields={
            **base,
            "project": result.get("project"),
            "aedt_version": result.get("aedt_version"),
            "n_designs": len(designs),
            "read_from": "a copy, through AEDT",
            "unread": unread,
        },
        tags=["em_project", "aedt"],
        level=Level.TOOL,
        method="tool",
        evidence={"tool": "AEDT " + str(result.get("aedt_version", "")), "copied_as": copied_name},
    )
    for design in designs:
        objects = design.get("objects") or {}
        fields = {key: value for key, value in design.items() if key not in ("objects", "unread")}
        fields.update({
            **base,
            "design": design["name"],
            **_design_provenance_fields(design.get("type")),
            "materials": sorted(set(objects.values())),
            "n_objects": len(objects),
        })
        variables = design.get("variables") or {}
        setups = design.get("setups") or {}
        yield AssetDraft(
            kind="design",
            title=f"{rec.name} > {design['name']}",
            locator=f"design:{design['name']}",
            text=" ".join(
                [
                    design["name"],
                    str(design.get("type", "")),
                    str(design.get("solution_type", "")),
                    *(f"{name} = {value}" for name, value in variables.items()),
                    *(design.get("excitations") or []),
                    *(design.get("boundaries") or []),
                    *(f"{setup}: {', '.join(sweeps)}" for setup, sweeps in setups.items()),
                    *(f"{name}: {material}" for name, material in objects.items()),
                ]
            ),
            fields=fields,
            tags=["design", "aedt"],
            level=Level.TOOL,
            method="tool",
            evidence={
                "tool": "AEDT " + str(result.get("aedt_version", "")),
                "unread": design.get("unread") or [],
            },
            parent="root",
        )
