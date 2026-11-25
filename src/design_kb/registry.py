"""Connector registry: built-ins first, third-party plugins through entry points."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from importlib import metadata

from .contracts import Connector, ContainerExpander

ENTRY_POINT_GROUP = "design_kb.connectors"
EXPANDER_ATTR = "expand"


class ConnectorRegistry:
    """Resolves a file extension to the connector that handles it."""

    def __init__(self) -> None:
        self._connectors: list[Connector] = []
        self._expanders: list[ContainerExpander] = []
        self._by_id: dict[str, Connector | ContainerExpander] = {}

    def register(self, plugin: Connector | ContainerExpander) -> None:
        if plugin.id in self._by_id:
            raise ValueError(f"duplicate plugin id: {plugin.id}")
        self._by_id[plugin.id] = plugin
        if hasattr(plugin, EXPANDER_ATTR):
            self._expanders.append(plugin)  # type: ignore[arg-type]
        else:
            self._connectors.append(plugin)  # type: ignore[arg-type]

    def resolve(self, ext: str) -> Connector | None:
        ext = ext.lstrip(".").lower()
        for connector in self._connectors:
            if ext in connector.extensions:
                return connector
        return None

    def expander_for(self, ext: str) -> ContainerExpander | None:
        ext = ext.lstrip(".").lower()
        for expander in self._expanders:
            if ext in expander.extensions:
                return expander
        return None

    def all(self) -> list[Connector | ContainerExpander]:
        return list(self._connectors) + list(self._expanders)

    @property
    def ids(self) -> list[str]:
        return [plugin.id for plugin in self.all()]


def load_entry_points(group: str = ENTRY_POINT_GROUP) -> Iterable[object]:
    """Yield plugin objects advertised by installed packages."""
    for entry_point in metadata.entry_points(group=group):
        try:
            yield entry_point.load()
        except Exception as exc:  # a broken plugin must not stop the others
            logging.getLogger("design_kb").warning(
                "skipping plugin entry point %s: %s", entry_point.name, exc
            )


def build_registry(
    builtins: Iterable[object], extra: Iterable[object] = (), disabled: Iterable[str] = ()
) -> ConnectorRegistry:
    """Assemble the registry from built-ins, entry points and test doubles."""
    registry = ConnectorRegistry()
    blocked = {str(name) for name in disabled}
    for plugin in (*builtins, *extra):
        if plugin.id in blocked:
            continue
        registry.register(plugin)
    return registry
