"""Built-in connectors and the default registry."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterable
from typing import Any

from ..registry import ConnectorRegistry, build_registry
from .ads import AdsConnector
from .ansys import AnsysConnector
from .antenna import AntennaPatternConnector
from .archive import TarExpander, ZipExpander
from .cad import CadConnector
from .catalog import CatalogConnector
from .cst import CstConnector
from .docbuilder import DocumentBuilder  # re-exported for third-party connectors
from .gds import GdsConnector
from .hdl import ConstraintConnector, HdlConnector
from .ibis import IbisConnector
from .images import ImageConnector, SvgConnector
from .instrument import InstrumentTraceConnector
from .ipc2581 import Ipc2581Connector
from .markup import EpubConnector, HtmlConnector
from .netlist import NetlistConnector
from .office import DocxConnector, LegacyOfficeConnector, PptxConnector, XlsxConnector
from .pcb import EagleConnector, KicadConnector
from .pcb_exchange import ExcellonConnector, GerberConnector, Ipc356Connector, OdbConnector
from .pdf import PdfConnector
from .rfauto_helm import RfautoHelmConnector
from .rfauto_knowledge import RfautoKnowledgeConnector
from .rfauto_point import RfautoPointConnector
from .rfauto_run import RfautoRunConnector
from .scripts import ScriptConnector
from .sonnet import SonnetConnector
from .sparam_file import SParamFileConnector
from .structured import StructuredDataConnector
from .tables import ArrayConnector, TableConnector
from .text import TextConnector

# Order matters twice over. Trigger connectors come first: they get the chance to
# claim a folder before anything else looks at the files in it. Connectors that
# share an extension are tried top to bottom, each able to pass on a file.
#
# Two shared extensions in this list: ``csv`` — RfautoPointConnector answers to
# it, declines the tables that are not S-parameter curves through ``accepts``,
# and sits above TableConnector, which takes what falls through — and the layout
# extensions ``gds``/``gds2``/``oas`` — GdsConnector reads them, and sits above
# ConstraintConnector, which registers them with a note when it falls through
# (OASIS falls through while the gdstk extra is missing). Every other extension
# below (ts, lib, def, m, brd and the rest) is claimed by one connector only.
BUILTIN = (
    RfautoRunConnector(),
    RfautoKnowledgeConnector(),
    RfautoPointConnector(),
    RfautoHelmConnector(),
    PdfConnector(),
    EpubConnector(),
    HtmlConnector(),
    DocxConnector(),
    PptxConnector(),
    XlsxConnector(),
    LegacyOfficeConnector(),
    ImageConnector(),
    SvgConnector(),
    CadConnector(),
    GdsConnector(),
    AnsysConnector(),
    AdsConnector(),
    SonnetConnector(),
    SParamFileConnector(),
    AntennaPatternConnector(),
    IbisConnector(),
    InstrumentTraceConnector(),
    NetlistConnector(),
    CstConnector(),
    HdlConnector(),
    ConstraintConnector(),
    ScriptConnector(),
    TableConnector(),
    ArrayConnector(),
    KicadConnector(),
    EagleConnector(),
    GerberConnector(),
    ExcellonConnector(),
    Ipc356Connector(),
    Ipc2581Connector(),
    OdbConnector(),
    TextConnector(),
    StructuredDataConnector(),
    ZipExpander(),
    TarExpander(),
    CatalogConnector(),
)


REPO_GIT_URL = "git+https://github.com/geer1895/rfauto-kb.git"

# Optional extra -> modules probed with importlib.util.find_spec (no heavy imports on cold start).
OPTIONAL_EXTRAS: dict[str, tuple[str, ...]] = {
    "docs": ("pypdfium2", "pdfplumber", "pypdf", "docx", "pptx", "openpyxl", "bs4", "PIL"),
    "ocr": ("pypdfium2", "rapidocr_onnxruntime"),
    "mcp": ("mcp",),
    "data": ("numpy", "h5py", "pyarrow", "scipy"),
    "vectors": ("onnxruntime", "tokenizers", "numpy"),
    "ann": ("usearch", "sqlite_vec"),
    "gds": ("gdstk",),
    "docling": ("docling",),
    "ansys": ("pyaedt",),
}

MODULE_TO_EXTRA: dict[str, str] = {
    "pypdfium2": "docs",
    "pdfplumber": "docs",
    "pypdf": "docs",
    "docx": "docs",
    "pptx": "docs",
    "openpyxl": "docs",
    "bs4": "docs",
    "PIL": "docs",
    "rapidocr_onnxruntime": "ocr",
    "mcp": "mcp",
    "numpy": "data",
    "h5py": "data",
    "pyarrow": "data",
    "scipy": "data",
    "onnxruntime": "vectors",
    "tokenizers": "vectors",
    "usearch": "ann",
    "sqlite_vec": "ann",
    "gdstk": "gds",
    "docling": "docling",
    "pyaedt": "ansys",
}

# Extensions whose built-in connector drops to L0 catalog fallback when an optional extra is absent.
EXT_EXTRA_REQUIREMENTS: dict[str, tuple[str, ...]] = {
    "pdf": ("docs",),
    "epub": ("docs",),
    "html": ("docs",),
    "htm": ("docs",),
    "docx": ("docs",),
    "pptx": ("docs",),
    "xlsx": ("docs",),
    "doc": ("docs",),
    "dot": ("docs",),
    "docm": ("docs",),
    "rtf": ("docs",),
    "odt": ("docs",),
    "wpd": ("docs",),
    "ppt": ("docs",),
    "pps": ("docs",),
    "odp": ("docs",),
    "xls": ("docs",),
    "xlsm": ("docs",),
    "ods": ("docs",),
    "wb2": ("docs",),
    "png": ("docs",),
    "jpg": ("docs",),
    "jpeg": ("docs",),
    "tif": ("docs",),
    "tiff": ("docs",),
    "bmp": ("docs",),
    "gif": ("docs",),
    "webp": ("docs",),
    "jp2": ("docs",),
    "j2k": ("docs",),
    "h5": ("data",),
    "hdf5": ("data",),
    "mat": ("data",),
    "parquet": ("data",),
    "oas": ("gds",),
}


def install_hint_for_extras(extras: Iterable[str]) -> str:
    """Return a copyable GitHub-only install command (never bare PyPI)."""
    ordered = sorted({e.strip() for e in extras if e and e.strip()})
    if not ordered:
        return ""
    spec = ",".join(ordered)
    return f'pip install ".[{spec}]"  (or: pip install "design-kb[{spec}] @ {REPO_GIT_URL}")'


def probe_extras() -> dict[str, dict[str, Any]]:
    """Probe optional extras without importing heavy packages."""
    status: dict[str, dict[str, Any]] = {}
    py313_plus = sys.version_info >= (3, 13)
    for extra, modules in OPTIONAL_EXTRAS.items():
        missing: list[str] = []
        for mod in modules:
            if importlib.util.find_spec(mod) is None:
                missing.append(mod)
        entry: dict[str, Any] = {
            "installed": len(missing) == 0,
            "missing_modules": missing,
            "install_hint": install_hint_for_extras([extra]) if missing else "",
        }
        if extra == "ocr" and py313_plus:
            entry["warning"] = (
                "rapidocr-onnxruntime is unavailable upstream on Python 3.13+ "
                "(requires python_version<'3.13'); use Python 3.11 or 3.12 for OCR."
            )
        status[extra] = entry
    return status


def missing_extras_for_ext(
    ext: str,
    extras_status: dict[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Return missing optional extra names needed to parse ``ext`` beyond L0."""
    norm = ext.lstrip(".").lower()
    needed = EXT_EXTRA_REQUIREMENTS.get(norm)
    if not needed:
        return []
    st = extras_status if extras_status is not None else probe_extras()
    return [name for name in needed if not st.get(name, {}).get("installed", False)]


def default_registry(disabled: Iterable[str] = ()) -> ConnectorRegistry:
    """Built-ins plus any plugins installed through the entry point group."""
    from ..registry import load_entry_points  # local import keeps the module header light

    return build_registry(BUILTIN, extra=list(load_entry_points()), disabled=disabled)


__all__ = [
    "AdsConnector",
    "AntennaPatternConnector",
    "ArrayConnector",
    "BUILTIN",
    "CadConnector",
    "CatalogConnector",
    "ConstraintConnector",
    "CstConnector",
    "DocxConnector",
    "DocumentBuilder",
    "EagleConnector",
    "EpubConnector",
    "ExcellonConnector",
    "GdsConnector",
    "GerberConnector",
    "HdlConnector",
    "HtmlConnector",
    "IbisConnector",
    "InstrumentTraceConnector",
    "Ipc2581Connector",
    "Ipc356Connector",
    "ImageConnector",
    "KicadConnector",
    "LegacyOfficeConnector",
    "NetlistConnector",
    "OdbConnector",
    "PdfConnector",
    "PptxConnector",
    "RfautoHelmConnector",
    "RfautoKnowledgeConnector",
    "RfautoPointConnector",
    "RfautoRunConnector",
    "SParamFileConnector",
    "ScriptConnector",
    "SonnetConnector",
    "StructuredDataConnector",
    "SvgConnector",
    "TableConnector",
    "TarExpander",
    "TextConnector",
    "XlsxConnector",
    "ZipExpander",
    "default_registry",
]
