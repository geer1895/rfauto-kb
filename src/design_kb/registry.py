"""Connector registry: built-ins first, third-party plugins through entry points."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from importlib import metadata, util
from pathlib import Path

from .contracts import Connector, ContainerExpander, accepts, triggers_of

ENTRY_POINT_GROUP = "design_kb.connectors"
EXPANDER_ATTR = "expand"


def has_library(name: str) -> bool:
    """Whether an optional library is installed, looked up without importing it."""
    try:
        if "." not in name:
            return util.find_spec(name) is not None
        # Walk dotted names without importing parent packages (which could execute arbitrary code).
        parts = name.split(".")
        spec = util.find_spec(parts[0])
        if spec is None:
            return False
        search_locs = list(spec.submodule_search_locations or ())
        for part in parts[1:]:
            found = None
            for loc in search_locs:
                base = Path(loc)
                pkg_init = base / part / "__init__.py"
                mod_file = base / f"{part}.py"
                if pkg_init.is_file():
                    found = [str(base / part)]
                    break
                if mod_file.is_file():
                    found = []
                    break
            if found is None:
                return False
            search_locs = found
        return True
    except (ImportError, ValueError, OSError):  # not there, or a broken package above it
        return False


def optional_parts(plugin: object) -> frozenset[str]:
    """Names of the optional libraries a plugin has on this machine, out of those it lists as ``optional``."""
    return frozenset(name for name in getattr(plugin, "optional", ()) if has_library(name))


def _matches_ext(plugin: object, ext: str) -> bool:
    """Whether ``plugin`` matches ``ext`` via exact ``extensions`` or optional ``ext_patterns``."""
    if ext in getattr(plugin, "extensions", ()):
        return True
    return any(pattern.match(ext) for pattern in getattr(plugin, "ext_patterns", ()))


class ConnectorRegistry:
    """Resolves a file, by trigger name or by extension, to its connector."""

    def __init__(self) -> None:
        self._connectors: list[Connector] = []
        self._expanders: list[ContainerExpander] = []
        self._by_id: dict[str, Connector | ContainerExpander] = {}
        self._triggers: dict[str, list[Connector]] = {}
        self._stamps: dict[tuple[str, str, bool], str] = {}

    def register(self, plugin: Connector | ContainerExpander) -> None:
        if plugin.id in self._by_id:
            raise ValueError(f"duplicate plugin id: {plugin.id}")
        self._by_id[plugin.id] = plugin
        if hasattr(plugin, EXPANDER_ATTR):
            self._expanders.append(plugin)  # type: ignore[arg-type]
        else:
            self._connectors.append(plugin)  # type: ignore[arg-type]
        for name in triggers_of(plugin):
            self._triggers.setdefault(name, []).append(plugin)  # type: ignore[arg-type]

    def resolve(self, ext: str, path: Path | None = None) -> Connector | None:
        """The connector for this extension; with ``path``, the first one that accepts it.

        Exact ``extensions`` matches are tried before dynamic ``ext_patterns`` matches.
        Connectors share extensions (every YAML file, say). One that only wants a
        particular shape implements ``accepts`` to say which files are really its
        own; the others fall through to the next connector, and finally to the
        catalog.
        """
        ext = ext.lstrip(".").lower()
        for connector in self.listing(ext):
            if path is None or not hasattr(connector, "accepts") or plugin_accepts(connector, path):
                return connector
        return None

    def listing(self, ext: str) -> list[Connector]:
        """The connectors that match this extension, exact matches first then ``ext_patterns``."""
        ext = ext.lstrip(".").lower()
        exact = [connector for connector in self._connectors if ext in connector.extensions]
        patterned = [
            connector
            for connector in self._connectors
            if ext not in connector.extensions and _matches_ext(connector, ext)
        ]
        return exact + patterned

    def stamp(self, plugin: object, ext: str, *, fallback: bool = False) -> str:
        """The version to record for ``plugin`` having read a file with this extension.

        A connector that reads through an optional library gets the parts it has
        on this machine appended to its version (``2+pypdfium2.pypdf``).
        Installing one later changes the stamp, so the next ordinary scan reads
        its files again instead of leaving them at the level they had. With
        ``fallback`` the file went to the catalog because nothing could read it,
        and the stamp carries the parts of every connector that lists the
        extension: the file is worth another look once one of them has what it
        needs. A file nothing optional has a say on keeps the plain version.
        """
        ext = ext.lstrip(".").lower()
        key = (plugin.id, ext, fallback)  # type: ignore[attr-defined]
        if key not in self._stamps:
            plugins = self.listing(ext) if fallback else [plugin]  # type: ignore[list-item]
            if not any(getattr(item, "optional", ()) for item in plugins):
                self._stamps[key] = plugin.version  # type: ignore[attr-defined]
            else:
                parts: set[str] = set()
                for item in plugins:
                    parts.update(optional_parts(item))
                self._stamps[key] = f"{plugin.version}+{'.'.join(sorted(parts))}"  # type: ignore[attr-defined]
        return self._stamps[key]

    def trigger_for(self, file_name: str, path: Path | None = None) -> Connector | None:
        """The connector that owns a folder through this file name, if it accepts it."""
        candidates = self._triggers.get(file_name.lower())
        if not candidates:
            return None
        if path is None:
            return candidates[0]
        for connector in candidates:
            if plugin_accepts(connector, path):
                return connector
        return None

    def get(self, plugin_id: str) -> Connector | ContainerExpander | None:
        """The registered connector with this id, or None when there is none (or it was disabled)."""
        return self._by_id.get(plugin_id)

    @property
    def trigger_names(self) -> frozenset[str]:
        return frozenset(self._triggers)

    def expander_for(self, ext: str, path: Path | None = None) -> ContainerExpander | None:
        ext = ext.lstrip(".").lower()
        for expander in self._expanders:
            if ext in expander.extensions:
                if path is None or not hasattr(expander, "accepts") or plugin_accepts(expander, path):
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
