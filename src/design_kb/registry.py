"""Connector registry: built-ins first, third-party plugins through entry points."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from importlib import metadata
from pathlib import Path

from .contracts import Connector, ContainerExpander, accepts, triggers_of

ENTRY_POINT_GROUP = "design_kb.connectors"
EXPANDER_ATTR = "expand"


class ConnectorRegistry:
    """Resolves a file, by trigger name or by extension, to its connector."""

    def __init__(self) -> None:
        self._connectors: list[Connector] = []
        self._expanders: list[ContainerExpander] = []
        self._by_id: dict[str, Connector | ContainerExpander] = {}
        self._triggers: dict[str, Connector] = {}

    def register(self, plugin: Connector | ContainerExpander) -> None:
        if plugin.id in self._by_id:
            raise ValueError(f"duplicate plugin id: {plugin.id}")
        self._by_id[plugin.id] = plugin
        if hasattr(plugin, EXPANDER_ATTR):
            self._expanders.append(plugin)  # type: ignore[arg-type]
        else:
            self._connectors.append(plugin)  # type: ignore[arg-type]
        for name in triggers_of(plugin):
            self._triggers.setdefault(name, plugin)  # type: ignore[arg-type]

    def resolve(self, ext: str, path: Path | None = None) -> Connector | None:
        """The connector for this extension; with ``path``, the first one that accepts it.

        Connectors share extensions (every YAML file, say). One that only wants a
        particular shape implements ``accepts`` to say which files are really its
        own; the others fall through to the next connector, and finally to the
        catalog.
        """
        ext = ext.lstrip(".").lower()
        for connector in self._connectors:
            if ext in connector.extensions:
                if path is None or not hasattr(connector, "accepts") or plugin_accepts(connector, path):
                    return connector
        return None

    def trigger_for(self, file_name: str) -> Connector | None:
        """The connector that owns a folder through this file name, if it accepts it."""
        connector = self._triggers.get(file_name.lower())
        if connector is None:
            return None
        return connector

    @property
    def trigger_names(self) -> frozenset[str]:
        return frozenset(self._triggers)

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


def plugin_accepts(connector: Connector, path) -> bool:
    """Whether a connector really handles this file or folder.

    Runs outside the pipeline's protection, so a connector that fails here must
    not take the whole scan down with it: any error counts as "not mine" and is
    logged. The file then falls through to the next connector.
    """
    try:
        return accepts(connector, path)
    except Exception as exc:
        logging.getLogger("design_kb").warning(
            "%s failed to recognise %s: %s: %s",
            connector.id, path, type(exc).__name__, str(exc)[:200],
        )
        return False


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
