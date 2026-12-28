"""Small rules shared by the tactics modules."""

from __future__ import annotations

from typing import Any

HEAVY_ARMOR = 0.4  # armor or magic_armor from which a unit counts as resistant


def tower_slot(tower: dict[str, Any]) -> Any:
    """The slot key as the bridge sent it. Never cast it, real IDs include strings such as "09"."""
    holder_id = tower.get("holder_id")
    return holder_id if holder_id is not None else tower.get("id")


def pick(source: dict[str, Any], *keys: str) -> dict[str, Any]:
    """The given keys in the given order, without missing or null values."""
    return {k: source[k] for k in keys if source.get(k) is not None}
