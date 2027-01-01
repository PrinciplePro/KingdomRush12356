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


def top_threats(state: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """Keep the pause subject visible even in a crowd. Never sort the input in place."""
    def priority(e):
        stopped = bool(e.get("blocked") or e.get("stunned") or e.get("effective_speed") == 0)
        eta, nodes = e.get("eta_sec"), e.get("nodes_to_goal")
        return stopped, eta if eta is not None else float("inf"), nodes if nodes is not None else float("inf")

    enemies = sorted(state.get("enemies") or [], key=priority)
    result = enemies[:limit]
    pause = state.get("last_auto_pause") or {}
    if result and pause.get("reason") == "leak_danger" and pause.get("tick") == (state.get("battle") or {}).get("tick"):
        subject = (pause.get("detail") or {}).get("enemy_id")
        if subject is not None:
            match = next((e for e in enemies[limit:] if e.get("id") == subject), None)
            if match:
                result[-1] = match
    return result
