"""Read-only preflight shared by the live smoke scripts. Checks what a bridge can do, not its version string."""

from __future__ import annotations

from typing import Any


def require_slot3(pong: dict[str, Any]) -> None:
    slot = pong.get("active_slot_idx")
    if slot != 3:
        raise AssertionError(f"ABORT: active_slot_idx == {slot!r}. Smoke tests run on disposable Slot 3 only!")


def require_fields(pong: dict[str, Any], reply: dict[str, Any], source: str, *fields: str) -> None:
    missing = [name for name in fields if reply.get(name) is None]
    if missing:
        raise AssertionError(
            f"Bridge {pong.get('bridge_version')!r} {source} lacks {', '.join(missing)}. "
            "Relaunch Kingdom Rush Origins from Steam to load the current adapter!"
        )
