"""Per-execute authorization for bounded, guarded actions at native stops."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from tactics.bridge_client import BridgeCommandError
from tactics.purchases import PurchaseQueue, Purchases, Quote
from tactics.reinforcements import Reinforcements, ReinforcementWatch
from tactics.retreat import HeroRetreat, Retreat

MAX_ACTIONS = 32
MAX_RESUMES = 8
MAX_CLICKS = 10  # One bounded native click_entity burst per blocker, never a retry.


class TowerUnblock(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: Literal["tower_unblock"]
    max_actions: int = Field(default=MAX_ACTIONS, ge=1, le=MAX_ACTIONS)


Order = Annotated[TowerUnblock | PurchaseQueue | HeroRetreat | Reinforcements, Field(discriminator="type")]
StandingOrders = Annotated[list[Order], Field(
    max_length=4, description="This execute only, at most one of each type. tower_unblock requires tower_blocked. "
    "purchase_queue buys FIFO at menu prices, keeping reserve_gold unspent. Omit gold_trigger when queuing. "
    "Use exact holder strings and menu templates or powers. Explicit build_complete and unowned stops hand back. "
    "hero_retreat moves one living non-clone once at hp/max <= hp_lte. Omit hero_low_hp. "
    "Use exact x,y or near_tower holder + offset (path_index only for front/back). "
    "With hero_retreat or reinforcements keep hero_died, hero_ready, leak_danger, life_lost, tower_blocked "
    "and tower_destroyed enabled. All leak alerts hand back. Retreat precedes reinforcements (power_2 only), "
    "then clicks, then purchases. move_accepted confirms the rally point only. "
    "32 actions and 8 resumes total. Returns executed, remaining, resumes and handoff. "
    "If head_unconfirmed, move_unconfirmed or cast_unconfirmed, inspect before reordering.",
)]
_ORDERS = TypeAdapter(StandingOrders)


def validate_orders(value: Any) -> list[Order] | None:
    if value is None:
        return None
    try:
        orders = _ORDERS.validate_python(value, strict=True)
    except ValidationError as exc:
        raise BridgeCommandError("INVALID_PARAMS", str(exc)) from exc
    if len({order.type for order in orders}) != len(orders):
        raise BridgeCommandError("INVALID_PARAMS", "Duplicate standing order type")
    return orders or None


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

    def __init__(self, order: TowerUnblock | None, queue: PurchaseQueue | None = None, *,
                 build_complete: bool = False, retreat: HeroRetreat | None = None,
                 reinforcements: Reinforcements | None = None):
        self.unblock = order
        self.queue = Purchases(queue) if queue else None
        self.retreat = Retreat(retreat) if retreat else None
        self.reinforcements = ReinforcementWatch(reinforcements) if reinforcements else None
        self._explicit_build = build_complete
        self._funds = self._borrowed_build = False
        self.executed: list[dict] = []
        self.resumes = 0
        self.handoff = ""
        self._others: list[str] = []
        self._pending: list[Target] = []
        self._seen: set[int] = set()
        self._clicked: list[Target] = []
        self._releasing: dict[int, Target] = {}
        self._epoch: int | None = None
        self._pause_tick: int | None = None
        self._pause_reason: str | None = None
        self._watch_error: dict | None = None
        self.interrupted_pause: dict | None = None

    def probe(self, *, initial: bool = False) -> dict:
        probe = {"purchase_probe": True} if self.queue else {}
        if self.retreat:
            probe["retreat_probe"] = self.retreat.spec if initial else True
        if self.reinforcements:
            probe["reinforcement_probe"] = self.reinforcements.spec if initial else True
        # Pure unblock also needs the unrounded native clock.
        return probe or {"order_probe": True}

    def report(self, reason: str) -> dict:
        extra = {"standing_order_error": self._watch_error} if self._watch_error else {}
        kind = "tower_unblock"
        if self.queue:
            kind = "combined" if self.unblock else "purchase_queue"
            extra.update(remaining=self.queue.remaining(), reserve_gold=self.queue.order.reserve_gold)
            if self.queue.unconfirmed:
                extra["head_unconfirmed"] = True
        if self.retreat:
            kind = "combined" if self.queue or self.unblock else "hero_retreat"
            extra["remaining_actions"] = {"hero_retreat": int(not self.retreat.done and not self.retreat.unconfirmed)}
            if self.retreat.target:
                extra["retreat_target"] = self.retreat.target
            if self.retreat.unconfirmed:
                extra["move_unconfirmed"] = True
        if self.reinforcements:
            watch = self.reinforcements
            kind = "combined" if self.queue or self.unblock or self.retreat else "reinforcements"
            extra["reinforcements"] = watch.spec
            extra.setdefault("remaining_actions", {})["reinforcements"] = watch.order.max_actions - watch.used
            if watch.unconfirmed:
                extra["cast_unconfirmed"] = True
                extra["remaining_actions"]["reinforcements"] = 0
        return {
            "type": kind,
            "executed": self.executed, "resumes": self.resumes, **extra,
            "handoff": self.handoff or reason,
            **({"other_pause_reasons": self._others} if self._others else {}),
        }

    def _arm_queue(self, guard: dict, quote: Quote | None) -> None:
        self._funds = bool(quote and quote.option)
        self._borrowed_build = bool(quote and not quote.option and not self._explicit_build)
        guard.update(gold_threshold=quote.threshold if quote else 0,
                     build_complete=self._explicit_build or self._borrowed_build,
                     borrow_build=self._borrowed_build)
        if quote:
            guard["head"] = quote.guard()

    def initial_guard(self, state: dict, seconds: float) -> dict | str:
        battle = state["battle"]
        if self.queue and state.get("guarded_purchases") is not True:
            raise BridgeCommandError("GUARD_UNAVAILABLE", "Reload the Lua bridge before using purchase_queue")
        if state.get("paused") is not True or state.get("gui_hidden"):
            return "unsafe_pause"
        if self.retreat:
            why = self.retreat.bind(state)
            if why:
                return why
        if self.reinforcements:
            why = self.reinforcements.bind(state)
            if why:
                return why
        self._epoch = state["event_epoch"]
        if (type(battle.get("tick")) is not int or type(state.get("event_seq")) is not int
                or not _number(state.get("simulation_ts"))):
            return "invalid_clock"
        guard = dict(initial=True, purchase_queue=bool(self.queue), epoch=state["event_epoch"], tick=battle["tick"],
                     event_seq=state["event_seq"], lives=battle.get("lives"), max_run_seconds=seconds,
                     unblock=bool(self.unblock), tick_ts=state["simulation_ts"])
        if self.retreat:
            guard["retreat"] = self.retreat.guard()
        if self.reinforcements:
            guard["reinforcements"] = self.reinforcements.guard()
        if any(t.get("blocked") and not t.get("is_holder") for t in state.get("towers") or []):
            if not self.unblock or (state.get("last_auto_pause") or {}).get("reason") != "tower_blocked":
                return "TOWER_BLOCKED"
            # Only a fresh, isolated block can be taken over.
            # Do not consume the edge or advance a tick to recreate it.
            self._last = dict(tick=battle["tick"], tick_ts=state["simulation_ts"])
            self._until = state["simulation_ts"] + seconds
            why = self._check(state, "tower_blocked")
            if why:
                return why
            return dict(guard, take_block=True, pause_tick=self._pause_tick, other_pause_reasons=self._others)
        if self.queue:
            quote = self.queue.quote(state)
            if isinstance(quote, str):
                return quote
            self._arm_queue(guard, quote)
        return guard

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
        if self._epoch is not None and state.get("event_epoch") != self._epoch:
            return "battle_changed"
        first = self._pause_tick is None
        if (type(state.get("event_epoch")) is not int or not isinstance(primary, str) or primary != reason
                or lap.get("tick") != (battle.get("tick") if first else self._pause_tick)):
            return "stale_pause"
        block_stop = primary == "tower_blocked"
        if state.get("standing_order_error"):
            self._watch_error = state["standing_order_error"]
        owned = {"tower_blocked"} if self.unblock else set()
        if self.retreat:
            owned.add("hero_low_hp")
        if self.reinforcements:
            owned.add("reinforcements_ready")
        if self._funds:
            owned.add("gold_threshold")
        if self._borrowed_build:
            owned.add("build_complete")
        witnessed = self._others
        self._others = []
        for source in (state, lap):
            others = source.get("other_pause_reasons")
            if others is not None:
                if not isinstance(others, list) or not all(isinstance(r, str) for r in others):
                    return "conflicting_pause"
                self._others.extend(others)
        if any(r not in self._others for r in witnessed):
            self._others = list(dict.fromkeys([*witnessed, *self._others]))
            return "conflicting_pause"
        if self._watch_error:
            return "WATCH_ERROR"
        if any(r not in owned for r in [primary, *self._others]):
            return "conflicting_pause" if self._others else primary
        block_stop |= "tower_blocked" in self._others
        now = state.get("simulation_ts")
        if (not _number(now) or not _number(battle.get("tick_ts")) or abs(now - battle["tick_ts"]) > .0051
                or now < self._last["tick_ts"]
                or (self._pause_tick is not None and now != self._last["tick_ts"])):
            return "invalid_clock"
        self._now = now
        if state.get("paused") is not True or state.get("gui_hidden"):
            return "unsafe_pause"
        tick = battle.get("tick")
        if (type(tick) is not int or tick < self._last["tick"] or not _number(battle.get("tick_ts"))
                or battle["tick_ts"] + .0051 < self._last["tick_ts"]
                or type(state.get("event_seq")) is not int):
            return "invalid_clock"
        if self.retreat:
            why = self.retreat.check(state, primary == "hero_low_hp" or "hero_low_hp" in self._others)
            if why:
                return why
        if self.reinforcements:
            why = self.reinforcements.check(state, primary == "reinforcements_ready" or "reinforcements_ready" in self._others)
            if why:
                return why
        if self.resumes >= MAX_RESUMES:
            return "resume_limit"
        targets = _targets(state, self._releasing)
        if isinstance(targets, str):
            return targets
        if first:
            if block_stop and not targets:
                return "no_blocker"
            if targets and not block_stop:
                return "TOWER_BLOCKED"
            detail = (lap.get("detail") or {}) if primary == "tower_blocked" else {}
            if "block_info" in detail and (detail["block_info"] or {}).get("clickable") is not True:
                return "not_clickable"
            if detail and not any(t.tower_id == detail.get("tower_id")
                                  and t.entity_id == (detail.get("block_info") or {}).get("blocker_id")
                                  for t in targets):
                return "stale_target"
            if any(t.entity_id in self._seen for t in targets):
                return "repeated_blocker"
            if (len(self.executed) + len(targets) > MAX_ACTIONS
                    or (self.unblock and len(self._seen) + len(targets) > self.unblock.max_actions)):
                return "action_limit"
            self._pending = targets
            self._pause_tick = tick
            self._pause_reason = primary
            self._seq = state["event_seq"]
            self._lives = battle.get("lives")
            # A second, targeted cold-card read must still be on this exact frame.
            self._last = {"tick": tick, "tick_ts": self._now}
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
        pending = sum(1 for watch in (self.retreat, self.reinforcements) if watch and watch.pending)
        if len(self.executed) + len(targets) + pending > MAX_ACTIONS:
            return "action_limit"
        if targets:
            dt = battle.get("tick_length")
            # At most two native ticks per click. State time is rounded to hundredths.
            ticks = 2 * sum(t.clicks for t in targets)
            if not _number(dt) or dt <= 0 or battle["tick_ts"] + .005 + ticks * dt > self._until:
                return "simulation_budget"
        elif self._now >= self._until:
            return "simulation_budget"
        return None

    def next_step(self, state: dict, reason: str) -> tuple[str, dict] | None:
        why = self._check(state, reason)
        if why:
            self.handoff = why
            return None
        guard = {"epoch": state["event_epoch"], "tick": state["battle"]["tick"],
                 "pause_tick": self._pause_tick, "event_seq": self._seq, "tick_ts": self._now}
        guard.update(purchase_queue=bool(self.queue), reason=reason, lives=self._lives,
                     other_pause_reasons=self._others, unblock=bool(self.unblock),
                     gold_stop=self._funds, build_stop=self._borrowed_build)
        if self.reinforcements:
            guard["reinforcements"] = self.reinforcements.guard()
        if self.retreat:
            guard["retreat"] = self.retreat.guard()
            if self.retreat.pending:
                guard["retreat_hit"] = self.retreat.hit
                return "move_hero", dict(self.retreat.spec["to"], hero_id=self.retreat.order.hero_id, pause_guard=guard)
        if self.reinforcements and self.reinforcements.pending:
            guard["reinforcement_hit"] = self.reinforcements.hit
            guard["reinforcement_ts"] = self.reinforcements.game_ts
            order = self.reinforcements.order
            return "cast_ability", dict(ability_id="power_2", slot=2, x=order.x, y=order.y, pause_guard=guard)
        if self._pending:
            target = self._pending[0]
            guard["tower_id"] = target.tower_id
            guard["holder_id"] = target.holder_id
            return "click_entity", {"entity_id": target.entity_id, "clicks": target.clicks, "pause_guard": guard}
        if self.queue:
            quote = self.queue.quote(state)
            if isinstance(quote, str):
                self.handoff = quote
                return None
            if quote and len(self.executed) >= MAX_ACTIONS:
                self.handoff = "action_limit"
                return None
            if quote and quote.option and state["battle"]["gold"] >= quote.threshold:
                ticks = 1 if quote.item.cmd == "buy_tower_power" else 2
                dt = state["battle"].get("tick_length")
                if not _number(dt) or dt <= 0 or self._now + ticks * dt > self._until:
                    self.handoff = "simulation_budget"
                    return None
                self._gold_before = state["battle"]["gold"]
                guard.update(head=quote.guard(), gold=self._gold_before)
                return quote.item.cmd, dict(quote.params(), pause_guard=guard)
            self._arm_queue(guard, quote)
        guard["max_run_seconds"] = self._until - self._now
        return "set_paused", {"paused": False, "pause_guard": guard}

    def settlement_pause(self, state: dict) -> dict | None:
        """Link only this call's still-open stop to its final settlement frame."""
        lap = state.get("last_auto_pause") or {}
        tick = (state.get("battle") or {}).get("tick")
        if (self._pause_tick is None or self.handoff == "stale_pause" or state.get("event_epoch") != self._epoch
                or state.get("paused") is not True or lap.get("tick") != self._pause_tick
                or lap.get("reason") != self._pause_reason or tick != self._last["tick"]
                or tick <= self._pause_tick):
            return None
        return {"pause_tick": self._pause_tick, "other_pause_reasons": self._others}

    def note_conflicts(self, receipt: dict | None) -> None:
        """An interrupted burst or a stale guard may have no subsequent board read."""
        if isinstance(receipt, dict):
            reasons = receipt.get("other_pause_reasons")
            if isinstance(reasons, list) and all(isinstance(r, str) for r in reasons):
                self._others = list(dict.fromkeys([*self._others, *reasons]))

    def accept(self, cmd: str, response: dict) -> None:
        receipt = receipt_of(response)
        self.note_conflicts(receipt)
        # An interrupted burst can end before a board read. Retain only
        # attributable warning evidence, never a fabricated stop snapshot.
        pulses = response.get("pulse_ticks")
        if ("leak_danger" in self._others and self._pause_tick is not None
                and response.get("action") == cmd and type(pulses) is int
                and 0 < pulses <= (2 * MAX_CLICKS if cmd == "click_entity" else 2)
                and receipt["tick"] == self._last["tick"] + pulses and receipt["tick_ts"] > self._now
                and type(receipt.get("event_seq")) is int and receipt["event_seq"] >= self._seq):
            self.interrupted_pause = dict(pause_reason=self._pause_reason, pause_tick=self._pause_tick,
                                          tick=receipt["tick"], tick_ts=receipt["tick_ts"],
                                          event_seq=receipt["event_seq"], other_pause_reasons=self._others)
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
                    or type(pulses) is not int or not clicks <= pulses <= 2 * clicks
                    or receipt["tick"] != self._last["tick"] + pulses
                    or type(receipt.get("event_seq")) is not int or receipt["event_seq"] < self._seq
                    or response.get("still_clickable") is not False or not (cleared or releasing)):
                raise BridgeCommandError("UNSETTLED", "Tower unblock was not confirmed")
            self._clicked.append(self._pending.pop(0))
            if releasing:
                self._releasing[target.tower_id] = target
            else:
                self._releasing.pop(target.tower_id, None)
            self._seen.add(target.entity_id)
            self.executed.append({**({"cmd": cmd} if self.queue or self.retreat or self.reinforcements else {}),
                                  "holder_id": target.holder_id, "blocker_id": target.entity_id,
                                  "tick": receipt["tick"], "clicks": clicks,
                                  "status": "releasing" if releasing else "cleared"})
        elif cmd == "set_paused":
            if (response.get("paused") is not False or receipt["tick"] != self._last["tick"]
                    or receipt["tick_ts"] != self._now
                    or receipt.get("event_seq") != self._seq):
                raise BridgeCommandError("UNSETTLED", "Resume was not confirmed")
            self.resumes += 1
            if self.reinforcements:
                self.reinforcements.hit = None
                self.reinforcements.cast_at_stop = False
            self._clicked.clear()
            self._others = []
            self._pause_tick = self._pause_reason = self.interrupted_pause = None
        elif cmd == "move_hero" and self.retreat:
            if (receipt["tick"] != self._last["tick"] or receipt["tick_ts"] != self._now
                    or receipt.get("event_seq") != self._seq):
                raise BridgeCommandError("UNSETTLED", "Unexpected frame for hero retreat")
            self.retreat.verify_receipt(response)
        elif cmd == "cast_ability" and self.reinforcements:
            if (receipt["tick"] != self._last["tick"] or receipt["tick_ts"] != self._now
                    or receipt.get("event_seq") != self._seq):
                raise BridgeCommandError("UNSETTLED", "Unexpected frame for reinforcement cast")
            self.reinforcements.verify_receipt(response)
        elif self.queue and self.queue.current and cmd == self.queue.current.item.cmd:
            if (type(pulses) is not int or not 0 <= pulses <= (1 if cmd == "buy_tower_power" else 2)
                    or receipt["tick"] != self._last["tick"] + pulses or type(receipt.get("event_seq")) is not int
                    or receipt["event_seq"] < self._seq
                    or not self.queue.current.settled(response, receipt, self._gold_before)):
                raise BridgeCommandError("UNSETTLED", "Purchase receipt did not confirm the quoted order")
        else:
            raise BridgeCommandError("UNSETTLED", "Unexpected standing order receipt")
        self._last = receipt

    def confirm_move(self, state: dict) -> None:
        self.executed.append(self.retreat.confirm(state, self._last))

    def confirm_cast(self, state: dict) -> None:
        if state.get("event_epoch") != self._epoch:
            raise BridgeCommandError("UNSETTLED", "Battle changed after reinforcement cast")
        self.executed.append(self.reinforcements.confirm(state, self._last))

    def confirm_purchase(self, state: dict, result: dict) -> None:
        row = self.queue.confirm(state, result)
        if row is None:
            raise BridgeCommandError("UNSETTLED", "Fresh board did not confirm the purchased tower and gold")
        self.executed.append(row)
        # A confirmed replacement can retire a previously cleared P1 target.
        self._clicked = [t for t in self._clicked if t.holder_id != row["holder_id"]]
