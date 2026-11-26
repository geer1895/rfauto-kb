"""Built-in connectors and the default registry."""

from __future__ import annotations

from collections.abc import Iterable

from ..registry import ConnectorRegistry, build_registry
from .ansys import AnsysConnector
from .archive import ZipExpander
from .cad import CadConnector
from .catalog import CatalogConnector
from .docbuilder import DocumentBuilder  # re-exported for third-party connectors
from .images import ImageConnector, SvgConnector
from .markup import EpubConnector, HtmlConnector
from .office import DocxConnector, LegacyOfficeConnector, PptxConnector, XlsxConnector
from .pdf import PdfConnector
from .rfauto_knowledge import RfautoKnowledgeConnector
from .rfauto_point import RfautoPointConnector
from .rfauto_run import RfautoRunConnector
from .structured import StructuredDataConnector
from .text import TextConnector

# Order matters twice over. Trigger connectors come first: they get the chance to
# claim a folder before anything else looks at the files in it. Connectors that
# share an extension are tried top to bottom, each able to pass on a file.
BUILTIN = (
    RfautoRunConnector(),
    RfautoKnowledgeConnector(),
    RfautoPointConnector(),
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
    AnsysConnector(),
    TextConnector(),
    StructuredDataConnector(),
    ZipExpander(),
    CatalogConnector(),
)


def default_registry(disabled: Iterable[str] = ()) -> ConnectorRegistry:
    """Built-ins plus any plugins installed through the entry point group."""
    from ..registry import load_entry_points  # local import keeps the module header light

    return build_registry(BUILTIN, extra=list(load_entry_points()), disabled=disabled)


__all__ = [
    "BUILTIN",
    "CadConnector",
    "CatalogConnector",
    "DocxConnector",
    "DocumentBuilder",
    "EpubConnector",
    "HtmlConnector",
    "ImageConnector",
    "LegacyOfficeConnector",
    "PdfConnector",
    "PptxConnector",
    "RfautoKnowledgeConnector",
    "RfautoPointConnector",
    "RfautoRunConnector",
    "StructuredDataConnector",
    "SvgConnector",
    "TextConnector",
    "XlsxConnector",
    "ZipExpander",
    "default_registry",
]
