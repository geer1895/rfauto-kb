"""Built-in connectors and the default registry."""

from __future__ import annotations

from collections.abc import Iterable

from ..registry import ConnectorRegistry, build_registry
from .archive import ZipExpander
from .catalog import CatalogConnector
from .rfauto_run import RfautoRunConnector
from .text import TextConnector

# Trigger connectors come first: they get the chance to claim a folder before
# anything else looks at the files in it.
BUILTIN = (RfautoRunConnector(), TextConnector(), ZipExpander(), CatalogConnector())


def default_registry(disabled: Iterable[str] = ()) -> ConnectorRegistry:
    """Built-ins plus any plugins installed through the entry point group."""
    from ..registry import load_entry_points  # local import keeps the module header light

    return build_registry(BUILTIN, extra=list(load_entry_points()), disabled=disabled)


__all__ = [
    "BUILTIN",
    "CatalogConnector",
    "RfautoRunConnector",
    "TextConnector",
    "ZipExpander",
    "default_registry",
]
