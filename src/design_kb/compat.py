"""Read-only folder compatibility scanner and offline model/parser doctor.

Pure standard library at import time: optional packages are located via
``importlib.util.find_spec`` and external CLIs via ``shutil.which``.
No network calls, no model downloads, and no writes to scanned folders.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

from .config import DEFAULT_EXCLUDE_DIRS, LibraryConfig
from .connectors import default_registry

# Exact 41 built-in connector verification depth labels synced with docs/connector_table.py.
CONNECTOR_VERIFICATION_DEPTH: dict[str, str] = {
    "rfauto_run": "Full Parsed & Dialect-Tested",
    "rfauto_knowledge": "Full Parsed & Dialect-Tested",
    "rfauto_point": "Full Parsed & Dialect-Tested",
    "rfauto_helm": "Full Parsed & Dialect-Tested",
    "pdf": "Optional Extra",
    "epub": "Optional Extra",
    "html": "Optional Extra",
    "docx": "Optional Extra",
    "pptx": "Optional Extra",
    "xlsx": "Optional Extra",
    "office_legacy": "Vendor / External CLI",
    "image": "Optional Extra",
    "svg": "Full Parsed & Dialect-Tested",
    "cad": "Full Parsed & Dialect-Tested",
    "ansys": "Static Header/Text Parsed",
    "ads": "Static Header/Text Parsed",
    "text": "Full Parsed & Dialect-Tested",
    "structured": "Full Parsed & Dialect-Tested",
    "zip": "Full Parsed & Dialect-Tested",
    "tar": "Full Parsed & Dialect-Tested",
    "netlist": "Full Parsed & Dialect-Tested",
    "cst": "Static Header/Text Parsed",
    "sonnet": "Full Parsed & Dialect-Tested",
    "gds": "Optional Extra",
    "hdl": "Full Parsed & Dialect-Tested",
    "constraints": "Full Parsed & Dialect-Tested",
    "sparam_file": "Full Parsed & Dialect-Tested",
    "antenna": "Full Parsed & Dialect-Tested",
    "ibis": "Full Parsed & Dialect-Tested",
    "instrument_trace": "Static Header/Text Parsed",
    "table": "Full Parsed & Dialect-Tested",
    "array": "Optional Extra",
    "script": "Full Parsed & Dialect-Tested",
    "kicad": "Full Parsed & Dialect-Tested",
    "eagle": "Full Parsed & Dialect-Tested",
    "gerber": "Full Parsed & Dialect-Tested",
    "excellon": "Full Parsed & Dialect-Tested",
    "ipc356": "Full Parsed & Dialect-Tested",
    "ipc2581": "Full Parsed & Dialect-Tested",
    "odb": "Full Parsed & Dialect-Tested",
    "catalog": "Catalog + Hints Only",
}

_OPTIONAL_PY_MODULES: tuple[str, ...] = (
    "pypdf",
    "docx",
    "pptx",
    "openpyxl",
    "bs4",
    "pypdfium2",
    "PIL",
    "numpy",
    "scipy",
    "h5py",
    "pyarrow",
    "gdstk",
    "watchdog",
    "duckdb",
    "mcp",
)

_OPTIONAL_CLI_TOOLS: tuple[str, ...] = (
    "soffice",
    "mineru",
    "marker_single",
    "docling",
)

_MODULE_EXTRA_HINT: dict[str, str] = {
    "pypdf": "docs",
    "pdfplumber": "docs",
    "docx": "docs",
    "pptx": "docs",
    "openpyxl": "docs",
    "bs4": "docs",
    "PIL": "docs",
    "pypdfium2": "ocr",
    "rapidocr_onnxruntime": "ocr",
    "numpy": "data",
    "scipy": "data",
    "h5py": "data",
    "pyarrow": "data",
    "gdstk": "gds",
    "mcp": "mcp",
    "pyaedt": "ansys",
    "docling": "docling",
}

_ONNX_CANDIDATES: tuple[str, ...] = (
    "model.onnx",
    "model_quantized.onnx",
    "model_int8.onnx",
    "model_qint8_avx512_vnni.onnx",
    "onnx/model.onnx",
    "onnx/model_quantized.onnx",
    "onnx/model_int8.onnx",
    "onnx/model_qint8_avx512_vnni.onnx",
)
_TOKENIZER_CANDIDATES: tuple[str, ...] = ("tokenizer.json", "onnx/tokenizer.json")
_COMPOUND_TAR_EXTS: tuple[str, ...] = ("tar.gz", "tar.bz2", "tar.xz", "tar.zst")
_EXCLUDE_DIRS_LOWER = frozenset(name.lower() for name in DEFAULT_EXCLUDE_DIRS)
_MAX_SAMPLE_EXTS = 10


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, OSError):
        return False


def _has_cli(name: str) -> bool:
    try:
        return shutil.which(name) is not None
    except (OSError, ValueError):
        return False


def _extract_ext(name: str) -> str:
    low = name.lower()
    for compound in _COMPOUND_TAR_EXTS:
        if low.endswith("." + compound):
            return compound
    suffix = Path(low).suffix
    return suffix[1:] if suffix.startswith(".") else ""


def _find_first(folder: Path, candidates: tuple[str, ...]) -> str | None:
    for rel in candidates:
        if (folder / rel).is_file():
            return rel
    return None


def _recommended_extras_for_scan(
    connector_counts: dict[str, int],
    ext_counts: Counter[str],
) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []

    docs_connectors = [c for c in ("pdf", "docx", "pptx", "xlsx", "html", "epub") if connector_counts.get(c, 0) > 0]
    if docs_connectors:
        needed_mods = {
            "pdf": ("pypdf", "pdfplumber"),
            "docx": ("docx",),
            "pptx": ("pptx",),
            "xlsx": ("openpyxl",),
            "html": ("bs4",),
            "epub": ("bs4",),
        }
        missing = sorted({m for conn in docs_connectors for m in needed_mods[conn] if not _has_module(m)})
        if missing:
            recs.append({
                "extra": "docs",
                "install": 'pip install -e ".[docs]"',
                "connectors": docs_connectors,
                "missing": missing,
                "reason": "Parse PDF, Office, HTML, and EPUB documents beyond catalog metadata.",
            })

    if connector_counts.get("image", 0) > 0 or connector_counts.get("pdf", 0) > 0:
        missing_ocr = [m for m in ("pypdfium2", "rapidocr_onnxruntime") if not _has_module(m)]
        if missing_ocr:
            recs.append({
                "extra": "ocr",
                "install": 'pip install -e ".[ocr]"',
                "connectors": [c for c in ("image", "pdf") if connector_counts.get(c, 0) > 0],
                "missing": missing_ocr,
                "reason": "Extract text from bitmap images and scanned PDF pages offline.",
            })

    if connector_counts.get("array", 0) > 0:
        missing_data = [m for m in ("numpy", "scipy", "h5py", "pyarrow") if not _has_module(m)]
        if missing_data:
            recs.append({
                "extra": "data",
                "install": 'pip install -e ".[data]"',
                "connectors": ["array"],
                "missing": missing_data,
                "reason": "Inspect NPY/NPZ, MAT, HDF5, and Parquet arrays and summary statistics.",
            })

    if connector_counts.get("gds", 0) > 0 or ext_counts.get("oas", 0) > 0:
        if not _has_module("gdstk"):
            recs.append({
                "extra": "gds",
                "install": 'pip install -e ".[gds]"',
                "connectors": ["gds"],
                "missing": ["gdstk"],
                "reason": "Read OASIS layouts and compute full polygon coverage for GDSII/OASIS.",
            })

    if connector_counts.get("office_legacy", 0) > 0 and not _has_cli("soffice"):
        recs.append({
            "extra": "soffice",
            "install": "Install LibreOffice so `soffice` is available on PATH.",
            "connectors": ["office_legacy"],
            "missing": ["soffice"],
            "reason": "Convert legacy DOC/PPT/XLS/RTF/ODF files before parsing.",
        })

    if connector_counts.get("ansys", 0) > 0 and not _has_module("pyaedt"):
        recs.append({
            "extra": "ansys",
            "install": 'pip install -e ".[ansys]"',
            "connectors": ["ansys"],
            "missing": ["pyaedt"],
            "reason": "Optional L2 PyAEDT read (requires local Ansys license; static L1 works without it).",
        })

    return recs


def inspect_folder_compat(folder: Path | str, *, max_files: int = 50_000) -> dict[str, Any]:
    """Walk ``folder`` strictly read-only and summarize connector compatibility.

    Never mutates files in ``folder`` and gracefully handles missing or
    unreadable directories.
    """
    target = Path(folder)
    limit = max(0, int(max_files))
    base_result: dict[str, Any] = {
        "folder": str(target),
        "by_connector": {},
        "by_extension": {},
        "catalog_only_exts": [],
        "recommended_extras": [],
        "total_files": 0,
        "total_bytes": 0,
        "truncated": False,
        "unreadable_dirs": 0,
    }
    if not target.exists():
        base_result["error"] = f"folder not found: {target}"
        return base_result
    if not target.is_dir():
        base_result["error"] = f"path is not a directory: {target}"
        return base_result

    registry = default_registry()
    conn_counts: Counter[str] = Counter()
    conn_bytes: Counter[str] = Counter()
    conn_exts: dict[str, set[str]] = {}
    ext_counts: Counter[str] = Counter()
    catalog_ext_counts: Counter[str] = Counter()
    total_files = 0
    total_bytes = 0
    truncated = False
    unreadable_dirs = 0

    def _on_walk_error(_err: OSError) -> None:
        nonlocal unreadable_dirs
        unreadable_dirs += 1

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False, onerror=_on_walk_error):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _EXCLUDE_DIRS_LOWER)
        for fname in sorted(filenames):
            if total_files >= limit:
                truncated = True
                break
            file_path = Path(dirpath) / fname
            try:
                st = file_path.stat()
                size = int(st.st_size)
            except OSError:
                size = 0

            ext = _extract_ext(fname)
            ext_label = f".{ext}" if ext else "(none)"

            plugin = registry.trigger_for(fname, file_path)
            if plugin is None and ext:
                plugin = registry.expander_for(ext, file_path)
            if plugin is None:
                plugin = registry.resolve(ext, file_path)
            conn_id = plugin.id if plugin is not None else "catalog"

            total_files += 1
            total_bytes += size
            conn_counts[conn_id] += 1
            conn_bytes[conn_id] += size
            conn_exts.setdefault(conn_id, set()).add(ext_label)
            ext_counts[ext_label] += 1
            if conn_id == "catalog":
                catalog_ext_counts[ext_label] += 1
        if truncated:
            break

    by_connector = {
        cid: {
            "count": int(cnt),
            "bytes": int(conn_bytes[cid]),
            "verification_depth": CONNECTOR_VERIFICATION_DEPTH.get(cid, "Catalog + Hints Only"),
            "sample_exts": sorted(conn_exts.get(cid, set()))[:_MAX_SAMPLE_EXTS],
        }
        for cid, cnt in sorted(conn_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    by_extension = {
        ext: int(cnt)
        for ext, cnt in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    }
    catalog_only_exts = [
        {"ext": ext, "count": int(cnt)}
        for ext, cnt in sorted(catalog_ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    plain_ext_counts: Counter[str] = Counter(
        {k.lstrip("."): v for k, v in ext_counts.items() if k != "(none)"}
    )
    recommended_extras = _recommended_extras_for_scan(dict(conn_counts), plain_ext_counts)

    return {
        "folder": str(target),
        "by_connector": by_connector,
        "by_extension": by_extension,
        "catalog_only_exts": catalog_only_exts,
        "recommended_extras": recommended_extras,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "truncated": truncated,
        "unreadable_dirs": unreadable_dirs,
    }


def _probe_local_model_dir(spec: str, *, kind: str, onnx_available: bool, provider: str) -> dict[str, Any]:
    cleaned = (spec or "").strip()
    info: dict[str, Any] = {
        "configured": bool(cleaned),
        "spec": cleaned,
        "is_hashing": cleaned in ("hashing", "token-hashing"),
        "exists": None,
        "model_file": None,
        "tokenizer_file": None,
        "has_model_onnx": None,
        "has_tokenizer_json": None,
        "active_providers": [],
        "error": None,
    }
    if kind == "vector_encoder":
        info["supports_sparse"] = None
        info["supports_colbert"] = None
        info["token_embedding_space"] = None

    if not cleaned:
        return info
    if kind == "vector_encoder" and info["is_hashing"]:
        info["exists"] = True
        info["supports_sparse"] = False
        info["supports_colbert"] = False
        info["token_embedding_space"] = None
        return info

    folder = Path(cleaned).expanduser()
    exists = folder.is_dir()
    info["exists"] = exists
    if not exists:
        info["error"] = f"model folder not found: {cleaned}"
        return info

    model_file = _find_first(folder, _ONNX_CANDIDATES)
    tok_file = _find_first(folder, _TOKENIZER_CANDIDATES)
    info["model_file"] = model_file
    info["tokenizer_file"] = tok_file
    info["has_model_onnx"] = model_file is not None
    info["has_tokenizer_json"] = tok_file is not None
    if model_file is None or tok_file is None:
        info["error"] = "missing ONNX model file or tokenizer.json"
        return info

    if not (onnx_available and _has_module("tokenizers") and _has_module("numpy")):
        info["error"] = "vectors extra not installed (onnxruntime, tokenizers, numpy)"
        return info

    try:
        if kind == "vector_encoder":
            from .vectors import OnnxEncoder

            enc = OnnxEncoder(folder, provider=provider)
            info["supports_sparse"] = bool(enc.supports_sparse)
            info["supports_colbert"] = bool(enc.supports_colbert)
            info["token_embedding_space"] = enc.token_embedding_space
            info["active_providers"] = list(enc.active_providers)
        else:
            from .vectors import OnnxReranker

            rr = OnnxReranker(folder, provider=provider)
            info["active_providers"] = list(rr.active_providers)
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def models_doctor(config: LibraryConfig) -> dict[str, Any]:
    """Inspect local ONNX Runtime providers, configured models, and optional parsers offline.

    Never downloads models or contacts remote endpoints. Never crashes when
    optional extras are absent.
    """
    configured_provider = str(getattr(config.models, "onnx_provider", "") or "")
    ort_installed = _has_module("onnxruntime")
    ort_version: str | None = None
    available_providers: list[str] = []
    resolved_providers: list[str] = []
    ort_error: str | None = None

    if ort_installed:
        try:
            import onnxruntime

            ort_version = getattr(onnxruntime, "__version__", None)
            available_providers = list(onnxruntime.get_available_providers())
            from .vectors import resolve_onnx_providers

            resolved_providers = resolve_onnx_providers(onnxruntime, configured_provider)
        except Exception as exc:
            ort_error = f"{type(exc).__name__}: {exc}"

    vec_info = _probe_local_model_dir(
        str(getattr(config.models, "vector_encoder", "") or ""),
        kind="vector_encoder",
        onnx_available=ort_installed and ort_error is None,
        provider=configured_provider,
    )
    rr_info = _probe_local_model_dir(
        str(getattr(config.models, "reranker", "") or ""),
        kind="reranker",
        onnx_available=ort_installed and ort_error is None,
        provider=configured_provider,
    )

    parsers: dict[str, dict[str, Any]] = {}
    for mod in _OPTIONAL_PY_MODULES:
        parsers[mod] = {
            "available": _has_module(mod),
            "kind": "python",
            "extra": _MODULE_EXTRA_HINT.get(mod),
        }
    for tool in _OPTIONAL_CLI_TOOLS:
        parsers[tool] = {
            "available": _has_cli(tool),
            "kind": "cli",
            "extra": _MODULE_EXTRA_HINT.get(tool),
        }

    recommended_extras: list[dict[str, Any]] = []
    if not ort_installed or not _has_module("tokenizers"):
        recommended_extras.append({
            "extra": "vectors",
            "install": 'pip install -e ".[vectors]"',
            "reason": "Run local ONNX dense/sparse/ColBERT embedding and cross-encoder reranking offline.",
        })

    return {
        "onnxruntime": {
            "installed": ort_installed,
            "version": ort_version,
            "available_providers": available_providers,
            "configured_provider": configured_provider,
            "resolved_providers": resolved_providers,
            "error": ort_error,
        },
        "vector_encoder": vec_info,
        "reranker": rr_info,
        "parsers": parsers,
        "recommended_extras": recommended_extras,
    }
