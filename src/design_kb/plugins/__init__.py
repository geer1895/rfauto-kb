"""Optional third-party and RFAuto family plugin adapters (zero rfauto imports)."""

from __future__ import annotations

from .registry import (
    PLUGIN_ENTRY_POINT_GROUP,
    discover_plugin_features,
    discover_plugins,
)
from .rfauto import (
    RfAutoKbGate,
    RfAutoKbHook,
    RfAutoKbPrior,
    rfauto_kb_gate,
    rfauto_kb_hook,
    rfauto_kb_prior,
)

__all__ = [
    "PLUGIN_ENTRY_POINT_GROUP",
    "RfAutoKbGate",
    "RfAutoKbHook",
    "RfAutoKbPrior",
    "discover_plugin_features",
    "discover_plugins",
    "rfauto_kb_gate",
    "rfauto_kb_hook",
    "rfauto_kb_prior",
]
