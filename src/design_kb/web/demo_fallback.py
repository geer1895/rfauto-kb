"""Honest empty-library notice helper (no hardcoded fake demo data)."""

from __future__ import annotations

from typing import Any

EMPTY_LIBRARY_NOTICE = (
    "Library is empty. Index a real folder with `dkb root add <name> <path>` and "
    "`dkb scan` (or generate synthetic fixtures explicitly via `dkb demo`)."
)


def empty_library_payload(**extra: Any) -> dict[str, Any]:
    """Return an honest empty-library JSON payload without fabricated data."""
    payload: dict[str, Any] = {
        "empty": True,
        "demo_fallback": False,
        "note": EMPTY_LIBRARY_NOTICE,
        "results": [],
        "items": [],
        "total": 0,
    }
    payload.update(extra)
    return payload


__all__ = ["EMPTY_LIBRARY_NOTICE", "empty_library_payload"]
