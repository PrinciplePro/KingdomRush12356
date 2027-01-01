"""Per-execute authorization and decisions for native, paused tower unblocks."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from tactics.bridge_client import BridgeCommandError

MAX_ACTIONS = 32
MAX_RESUMES = 8
MAX_CLICKS = 10  # One bounded native click_entity burst per blocker, never a retry.


class TowerUnblock(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: Literal["tower_unblock"]
    max_actions: int = Field(default=MAX_ACTIONS, ge=1, le=MAX_ACTIONS)


StandingOrders = Annotated[list[TowerUnblock], Field(
    max_length=1, description="This execute only. Unblock clickable towers at isolated tower_blocked stops. "
    "Other reasons or timed blocks hand back paused. Returns a standing_orders report.",
)]
_ORDERS = TypeAdapter(StandingOrders)


def validate_orders(value: Any) -> TowerUnblock | None:
    if value is None:
        return None
    try:
        orders = _ORDERS.validate_python(value, strict=True)
    except ValidationError as exc:
        raise BridgeCommandError("INVALID_PARAMS", str(exc)) from exc
    return orders[0] if orders else None


def pause_conflict(primary: str, others: Any) -> bool:
    """Any secondary reason outside the sole authorized pause is a veto."""
    if others is None:
        return False
    return not isinstance(others, list) or any(
        primary != "tower_blocked" or reason != "tower_blocked" for reason in others
    )


@dataclass(frozen=True)
class Target:
    tower_id: int
    holder_id: str
    entity_id: int
    clicks: int


def _targets(state: dict, releasing: dict[int, Target]) -> list[Target] | str:
    """Preflight the whole stop before touching even the first tower."""
    result = []
    for tower in state.get("towers") or []:
        if tower.get("is_holder") or not tower.get("blocked"):
            continue
        info = tower.get("block_info") or {}
        if not isinstance(info, dict):
            return "not_clickable"
        entity = info.get("blocker_id")
        tower_id, holder = tower.get("id"), tower.get("holder_id")
        matches = [i for i in state.get("interactables") or [] if i.get("id") == entity]
        if info.get("releasing") is True:
            prior = releasing.get(tower_id) if type(tower_id) is int else None
            if (prior is None or prior.holder_id != holder or type(entity) is not int or prior.entity_id != entity
                    or type(info.get("block_count")) is not int or info["block_count"] != 1
                    or tower.get("blocked") is not True
                    or info.get("clickable") is not False or matches):
                return "unconfirmed_tower"
            continue
        if info.get("clickable") is not True:
            return "not_clickable"
        if (tower.get("blocked") is not True or type(entity) is not int or type(tower_id) is not int
                or not isinstance(holder, str) or not holder
                or len(matches) != 1 or info.get("block_count", 1) != 1):
            return "ambiguous_blocker"
        item = matches[0]
        if (item.get("kind") != "tower_unblock" or item.get("ready") is not True
                or item.get("target_tower_id") != tower_id or item.get("target_holder_id") != holder):
            return "invalid_target"
        clicks = info.get("required_clicks", item.get("required_clicks", MAX_CLICKS))
        if (type(clicks) is not int or not 1 <= clicks <= MAX_CLICKS
                or item.get("required_clicks", clicks) != clicks):
            return "click_limit"
        result.append(Target(tower_id, holder, entity, clicks))
    if len({t.tower_id for t in result}) != len(result) or len({t.entity_id for t in result}) != len(result):
        return "ambiguous_blocker"
    return sorted(result, key=lambda t: t.tower_id)


def _number(value: Any) -> bool:
    return type(value) in (float, int) and isfinite(value)


def receipt_of(response: dict) -> dict:
    receipt = response.get("receipt")
    if (not isinstance(receipt, dict) or type(receipt.get("tick")) is not int
            or not _number(receipt.get("tick_ts"))):
        raise BridgeCommandError("RECEIPT_UNAVAILABLE", "Missing native write receipt. Settlement unknown.")
    return receipt


class Executor:
    """One invocation only. The session owns all I/O, slot checks and the single wall deadline."""

    def __init__(self, order: TowerUnblock):
        self.order = order
        self.executed: list[dict] = []
        self.resumes = 0
        self.handoff = ""
        self._others: list[str] = []
        self._pending: list[Target] = []
        self._seen: set[int] = set()
        self._clicked: list[Target] = []
        self._releasing: dict[int, Target] = {}
        self._pause_tick: int | None = None

    def report(self, reason: str) -> dict:
        return {
            "type": self.order.type, "executed": self.executed, "resumes": self.resumes,
            "handoff": self.handoff or reason,
            **({"other_pause_reasons": self._others} if self._others else {}),
        }

    def start(self, response: dict, seconds: float) -> None:
        receipt = receipt_of(response)
        if response.get("paused") is not False:
            raise BridgeCommandError("UNSETTLED", "Initial advance was not confirmed")
        # Native receipts carry unrounded simulation time, including settlement ticks.
        self._until = receipt["tick_ts"] + seconds
        self._last = receipt

    def _check(self, state: dict, reason: str) -> str | None:
        lap, battle = state.get("last_auto_pause") or {}, state["battle"]
        primary = lap.get("reason")
        for source in (state, lap):
            others = source.get("other_pause_reasons")
            if pause_conflict(primary, others):
                self._others = others if isinstance(others, list) else []
                return "conflicting_pause"
        if reason != "tower_blocked" or primary != reason:
            return primary or reason
        if state.get("paused") is not True or state.get("gui_hidden"):
            return "unsafe_pause"
        tick = battle.get("tick")
        if (type(tick) is not int or tick < self._last["tick"] or not _number(battle.get("tick_ts"))
                or battle["tick_ts"] + .0051 < self._last["tick_ts"]
                or type(state.get("event_seq")) is not int):
            return "invalid_clock"
        first = self._pause_tick is None
        if lap.get("tick") != (tick if first else self._pause_tick):
            return "stale_pause"
        if self.resumes >= MAX_RESUMES:
            return "resume_limit"
        targets = _targets(state, self._releasing)
        if isinstance(targets, str):
            return targets
        if first:
            if not targets:
                return "no_blocker"
            detail = lap.get("detail") or {}
            if "block_info" in detail and (detail["block_info"] or {}).get("clickable") is not True:
                return "not_clickable"
            if detail and not any(t.tower_id == detail.get("tower_id")
                                  and t.entity_id == (detail.get("block_info") or {}).get("blocker_id")
                                  for t in targets):
                return "stale_target"
            if any(t.entity_id in self._seen for t in targets):
                return "repeated_blocker"
            if len(self.executed) + len(targets) > self.order.max_actions:
                return "action_limit"
            self._pending = targets
            self._pause_tick = tick
            self._seq = state["event_seq"]
            self._lives = battle.get("lives")
        else:
            # A signal or a new blocker during a native microstep belongs to the AI.
            if state["event_seq"] != self._seq or battle.get("lives") != self._lives:
                return "event_during_settlement"
            if (tick != self._last["tick"] or abs(battle["tick_ts"] - self._last["tick_ts"]) > .0051
                    or targets != self._pending):
                return "board_changed"
            # Recheck every accepted tower, including those whose animation
            # finished during a later tower's click burst at this same stop.
            towers = {t.get("id"): t for t in state.get("towers") or []}
            for target in self._clicked:
                tower = towers.get(target.tower_id)
                if not tower or tower.get("is_holder") or tower.get("holder_id") != target.holder_id:
                    return "unconfirmed_tower"
                if tower.get("blocked") is False:
                    self._releasing.pop(target.tower_id, None)
                elif tower.get("blocked") is not True or self._releasing.get(target.tower_id) != target:
                    return "unconfirmed_tower"
        if targets:
            dt = battle.get("tick_length")
            # At most two native ticks per click. State time is rounded to hundredths.
            ticks = 2 * sum(t.clicks for t in targets)
            if not _number(dt) or dt <= 0 or battle["tick_ts"] + .005 + ticks * dt > self._until:
                return "simulation_budget"
        elif self._last["tick_ts"] >= self._until:
            return "simulation_budget"
        return None

    def next_step(self, state: dict, reason: str) -> tuple[str, dict] | None:
        why = self._check(state, reason)
        if why:
            self.handoff = why
            return None
        guard = {"epoch": state["event_epoch"], "tick": state["battle"]["tick"],
                 "pause_tick": self._pause_tick, "event_seq": self._seq}
        if self._pending:
            target = self._pending[0]
            guard["tower_id"] = target.tower_id
            return "click_entity", {"entity_id": target.entity_id, "clicks": target.clicks, "pause_guard": guard}
        guard["max_run_seconds"] = self._until - self._last["tick_ts"]
        return "set_paused", {"paused": False, "pause_guard": guard}

    def accept(self, cmd: str, response: dict) -> None:
        receipt = receipt_of(response)
        if (response.get("settled") is False or response.get("settlement") in ("pending", "unknown")
                or receipt["tick_ts"] < self._last["tick_ts"] or receipt["tick"] < self._last["tick"]):
            raise BridgeCommandError("UNSETTLED", "Native order has not settled")
        if cmd == "click_entity":
            target = self._pending[0]
            clicks = response.get("clicks_applied")
            blocked = response.get("target_tower_blocked")
            releasing = blocked is True and response.get("target_tower_releasing") is True
            cleared = blocked is False and response.get("target_tower_releasing", False) is False
            if (response.get("kind") != "tower_unblock" or response.get("entity_id") != target.entity_id
                    or response.get("target_tower_id") != target.tower_id
                    or response.get("target_holder_id") != target.holder_id
                    or type(clicks) is not int or not 1 <= clicks <= target.clicks
                    or response.get("still_clickable") is not False or not (cleared or releasing)):
                raise BridgeCommandError("UNSETTLED", "Tower unblock was not confirmed")
            self._clicked.append(self._pending.pop(0))
            if releasing:
                self._releasing[target.tower_id] = target
            else:
                self._releasing.pop(target.tower_id, None)
            self._seen.add(target.entity_id)
            self.executed.append({"holder_id": target.holder_id, "blocker_id": target.entity_id,
                                  "tick": receipt["tick"], "clicks": clicks,
                                  "status": "releasing" if releasing else "cleared"})
        else:
            if response.get("paused") is not False:
                raise BridgeCommandError("UNSETTLED", "Resume was not confirmed")
            self.resumes += 1
            self._clicked.clear()
            self._pause_tick = None
        self._last = receipt
