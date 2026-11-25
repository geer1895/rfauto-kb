"""Built-in connectors and the default registry."""

from __future__ import annotations

from collections.abc import Iterable

from ..registry import ConnectorRegistry, build_registry
from .archive import ZipExpander
from .catalog import CatalogConnector
from .text import TextConnector

BUILTIN = (TextConnector(), ZipExpander(), CatalogConnector())


def default_registry(disabled: Iterable[str] = ()) -> ConnectorRegistry:
    """Built-ins plus any plugins installed through the entry point group."""
    from ..registry import load_entry_points  # local import keeps the module header light

    return build_registry(BUILTIN, extra=list(load_entry_points()), disabled=disabled)


__all__ = [
    "BUILTIN",
    "CatalogConnector",
    "TextConnector",
    "ZipExpander",
    "default_registry",
]
