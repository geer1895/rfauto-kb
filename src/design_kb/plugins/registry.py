"""Discovery for third-party plugins registered under ``design_kb.plugins``."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from importlib import metadata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..features import FeatureSpec

PLUGIN_ENTRY_POINT_GROUP = "design_kb.plugins"

_LOG = logging.getLogger(__name__)


def discover_plugins() -> list[dict[str, Any]]:
    """Load installed plugins from the ``design_kb.plugins`` entry-point group.

    Broken plugins are logged and skipped so discovery never crashes the host process.
    """
    plugins: list[dict[str, Any]] = []
    try:
        entries = list(metadata.entry_points(group=PLUGIN_ENTRY_POINT_GROUP))
    except Exception:
        _LOG.warning("failed to query entry points for %s", PLUGIN_ENTRY_POINT_GROUP, exc_info=True)
        return plugins

    for ep in entries:
        try:
            loaded = ep.load()
        except Exception:
            _LOG.warning(
                "failed to load plugin entry point %r (%s)",
                getattr(ep, "name", "?"),
                getattr(ep, "value", "?"),
                exc_info=True,
            )
            continue
        plugins.append({
            "name": ep.name,
            "value": ep.value,
            "plugin": loaded,
        })
    return plugins


def _coerce_feature_spec(candidate: Any, FeatureSpecCls: type[Any]) -> Any | None:
    if isinstance(candidate, FeatureSpecCls):
        return candidate if candidate.feature_id.strip() else None
    if isinstance(candidate, Mapping):
        fid = candidate.get("feature_id")
        category = candidate.get("category", "plugin")
        default_enabled = candidate.get("default_enabled", False)
        if not isinstance(fid, str) or not fid.strip() or not isinstance(default_enabled, bool):
            return None
        req = candidate.get("requires_extras", ())
        req_tuple = tuple(str(item) for item in req) if isinstance(req, Iterable) and not isinstance(req, (str, bytes)) else ()
        return FeatureSpecCls(
            feature_id=fid.strip(),
            category=str(category),
            default_enabled=default_enabled,
            requires_extras=req_tuple,
            module_path=str(candidate.get("module_path", "")),
            description_en=str(candidate.get("description_en", "")),
            description_zh=str(candidate.get("description_zh", "")),
        )
    return None


def _extract_feature_specs(obj: Any, FeatureSpecCls: type[Any]) -> list[Any]:
    single = _coerce_feature_spec(obj, FeatureSpecCls)
    if single is not None:
        return [single]

    raw_features: Any = None
    if isinstance(obj, Mapping) and "features" in obj:
        raw_features = obj["features"]
    elif hasattr(obj, "features"):
        raw_features = obj.features
    elif callable(obj):
        try:
            produced = obj()
        except Exception:
            _LOG.warning("plugin feature callable %r raised an error", obj, exc_info=True)
            return []
        return _extract_feature_specs(produced, FeatureSpecCls)

    if raw_features is None:
        if isinstance(obj, Iterable) and not isinstance(obj, (str, bytes, Mapping)):
            raw_features = obj
        else:
            return []

    if callable(raw_features):
        try:
            raw_features = raw_features()
        except Exception:
            _LOG.warning("plugin features factory %r raised an error", raw_features, exc_info=True)
            return []

    if not isinstance(raw_features, Iterable) or isinstance(raw_features, (str, bytes, Mapping)):
        return []

    specs: list[Any] = []
    for item in raw_features:
        spec = _coerce_feature_spec(item, FeatureSpecCls)
        if spec is not None:
            specs.append(spec)
    return specs


def discover_plugin_features() -> list[FeatureSpec]:
    """Collect valid :class:`~design_kb.features.FeatureSpec` entries from third-party plugins."""
    from ..features import FeatureSpec as FeatureSpecCls

    specs: list[FeatureSpec] = []
    seen: set[str] = set()
    for entry in discover_plugins():
        plugin_obj = entry.get("plugin")
        try:
            extracted = _extract_feature_specs(plugin_obj, FeatureSpecCls)
        except Exception:
            _LOG.warning(
                "failed to extract features from plugin %r",
                entry.get("name", "?"),
                exc_info=True,
            )
            continue
        for spec in extracted:
            if spec.feature_id not in seen:
                seen.add(spec.feature_id)
                specs.append(spec)
    return specs
