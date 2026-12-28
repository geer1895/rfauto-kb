"""Plugin registry for RF engineering memory analyzers (``design_kb.analyzers``).

Mirrors :mod:`design_kb.registry`: built-ins are declared in Python with zero
optional imports, optional dependencies are probed via :func:`has_library`
without importing them, and third-party analyzers are discovered through the
``design_kb.analyzers`` entry-point group.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from importlib import metadata
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..registry import has_library

if TYPE_CHECKING:
    from ..store import Store

ENTRY_POINT_GROUP = "design_kb.analyzers"

_LOG = logging.getLogger("design_kb")


@runtime_checkable
class AnalyzerPlugin(Protocol):
    """Contract implemented by built-in and third-party RF memory analyzers."""

    id: str
    version: str
    optional: tuple[str, ...]
    summary: str

    def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
        """Run the analyzer read-only against ``store`` and return a JSON-safe dict."""


def optional_available(plugin: AnalyzerPlugin) -> frozenset[str]:
    """Return installed optional dependency names for ``plugin`` without importing them."""
    return frozenset(name for name in getattr(plugin, "optional", ()) if has_library(name))


def _coerce_plugin(candidate: object) -> AnalyzerPlugin | None:
    if isinstance(candidate, AnalyzerPlugin):
        pid = str(getattr(candidate, "id", "")).strip()
        if pid:
            return candidate
    return None


class AnalyzerRegistry:
    """Registry mapping analyzer IDs to :class:`AnalyzerPlugin` implementations."""

    def __init__(self) -> None:
        self._plugins: list[AnalyzerPlugin] = []
        self._by_id: dict[str, AnalyzerPlugin] = {}

    def register(self, plugin: AnalyzerPlugin) -> None:
        pid = str(getattr(plugin, "id", "")).strip()
        if not pid:
            raise ValueError("analyzer plugin id must not be empty")
        if pid in self._by_id:
            raise ValueError(f"duplicate analyzer id: {pid}")
        self._by_id[pid] = plugin
        self._plugins.append(plugin)

    def get(self, analyzer_id: str) -> AnalyzerPlugin | None:
        return self._by_id.get(str(analyzer_id).strip())

    def all(self) -> list[AnalyzerPlugin]:
        return list(self._plugins)

    @property
    def ids(self) -> list[str]:
        return sorted(self._by_id)

    def describe(self, plugin: AnalyzerPlugin) -> dict[str, Any]:
        opts = tuple(str(name) for name in getattr(plugin, "optional", ()))
        installed = sorted(optional_available(plugin))
        missing = [name for name in opts if name not in installed]
        return {
            "id": str(plugin.id),
            "version": str(plugin.version),
            "summary": str(plugin.summary),
            "optional": list(opts),
            "optional_available": installed,
            "optional_missing": missing,
        }

    def catalog(self) -> list[dict[str, Any]]:
        """Return deterministic sorted metadata for all registered analyzers."""
        return [self.describe(self._by_id[pid]) for pid in self.ids]

    def run(self, analyzer_id: str, store: Store, **kwargs: Any) -> dict[str, Any]:
        plugin = self.get(analyzer_id)
        if plugin is None:
            known = ", ".join(self.ids) or "(none)"
            raise KeyError(f"unknown analyzer {analyzer_id!r}; available: {known}")
        return plugin.run(store, **kwargs)


def load_entry_points(group: str = ENTRY_POINT_GROUP) -> Iterable[object]:
    """Yield analyzer plugin objects advertised via ``importlib.metadata.entry_points``."""
    try:
        entries = list(metadata.entry_points(group=group))
    except Exception as exc:
        _LOG.warning("failed to query analyzer entry points for %s: %s", group, exc)
        return
    for entry_point in entries:
        try:
            yield entry_point.load()
        except Exception as exc:  # a broken third-party plugin must not break others
            _LOG.warning(
                "skipping analyzer entry point %s: %s",
                getattr(entry_point, "name", "?"),
                exc,
            )


def build_analyzer_registry(
    builtins: Iterable[AnalyzerPlugin],
    extra: Iterable[object] = (),
    disabled: Iterable[str] = (),
) -> AnalyzerRegistry:
    """Assemble an :class:`AnalyzerRegistry` from built-ins and entry-point plugins.

    Built-ins are registered first. Entry-point plugins whose ``id`` already
    exists (for example, built-ins re-exported in ``pyproject.toml`` entry points)
    are skipped cleanly; distinct IDs are validated and registered.
    """
    registry = AnalyzerRegistry()
    blocked = {str(name).strip() for name in disabled}
    for plugin in builtins:
        if plugin.id in blocked:
            continue
        registry.register(plugin)
    for candidate in extra:
        plugin = _coerce_plugin(candidate)
        if plugin is None:
            _LOG.warning("skipping invalid analyzer entry point object: %r", candidate)
            continue
        pid = str(plugin.id).strip()
        if pid in blocked or registry.get(pid) is not None:
            continue
        registry.register(plugin)
    return registry


__all__ = [
    "AnalyzerPlugin",
    "AnalyzerRegistry",
    "ENTRY_POINT_GROUP",
    "build_analyzer_registry",
    "load_entry_points",
    "optional_available",
]
