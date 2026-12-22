"""Built-in connectors and the default registry."""

from __future__ import annotations

from collections.abc import Iterable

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
