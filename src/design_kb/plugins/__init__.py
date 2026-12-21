"""Optional third-party and RFAuto family plugin adapters (zero rfauto imports)."""

from __future__ import annotations

from .rfauto import RfAutoKbGate, RfAutoKbHook, rfauto_kb_gate, rfauto_kb_hook

__all__ = [
    "RfAutoKbGate",
    "RfAutoKbHook",
    "rfauto_kb_gate",
    "rfauto_kb_hook",
]
