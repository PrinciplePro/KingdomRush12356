"""One caller-defined reinforcement zone, scoped to a single guarded advance."""

from __future__ import annotations

from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator, model_validator

from tactics.bridge_client import BridgeCommandError


class Reinforcements(BaseModel):
    """Cast only power_2 when ready. Count living blockable ground enemies on the named path
    within both the inclusive node interval and the world-space radius of (x,y).
    blocked_ground requires a living friendly blocker. ground_intercept requires an unblocked,
    unstunned enemy with positive speed. An initially satisfied condition hands back without casting.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    type: Literal["reinforcements"]
    ability_id: Literal["power_2"]
    slot: Literal[2]
    condition: Literal["blocked_ground", "ground_intercept"]
    path_index: int = Field(gt=0)
    node_min: int = Field(gt=0)
    node_max: int = Field(gt=0)
    x: FiniteFloat
    y: FiniteFloat
    radius: FiniteFloat = Field(gt=0)
    min_enemies: int = Field(gt=0)
    max_actions: int = Field(ge=1, le=8)

    @field_validator("slot", mode="before")
    @classmethod
    def numeric_slot(cls, value):
        if type(value) is not int:
            raise ValueError("slot must be the integer 2")
        return value

    @model_validator(mode="after")
    def ordered_interval(self):
        if self.node_min > self.node_max:
            raise ValueError("node_min cannot exceed node_max")
        return self


def _number(value) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _button(state: dict) -> dict:
    if not isinstance(state.get("abilities"), list):
        return {}
    buttons = [a for a in state["abilities"] if isinstance(a, dict)
               and (a.get("slot") == 2 or a.get("id") == "power_2")]
    if len(buttons) == 1 and _is_power2(buttons[0], "id"):
        return buttons[0]
    return {}


def _is_power2(row: dict, key: str = "ability_id") -> bool:
    return row.get(key) == "power_2" and type(row.get("slot")) is int and row["slot"] == 2


def _cooling(button: dict, total: float) -> bool:
    return (isinstance(button, dict) and _is_power2(button, "id")
            and button.get("mode") == "cooldown" and button.get("usable") is False
            and button.get("ready") is False and button.get("disabled") is True
            and button.get("unusable_reason") == "ABILITY_COOLDOWN"
            and all(_number(button.get(k)) and button[k] > 0 and abs(button[k] - total) <= .005001
                    for k in ("cooldown_total", "cooldown_remaining")))


class ReinforcementWatch:
    def __init__(self, order: Reinforcements):
        self.order = order
        self.spec = order.model_dump()
        self.used = 0
        self.hit = None
        self.cast_at_stop = self.unconfirmed = False
        self.total = self.game_ts = None

    @property
    def pending(self) -> bool:
        return self.hit is not None and not self.cast_at_stop

    def guard(self) -> dict:
        return dict(self.spec, used=self.used)

    def bind(self, state: dict) -> str | None:
        if state.get("guarded_reinforcements") is not True:
            raise BridgeCommandError("GUARD_UNAVAILABLE", "Reload the Lua bridge before using reinforcements")
        if state.get("reinforcement_error"):
            return state["reinforcement_error"]
        s = state.get("reinforcement")
        if not isinstance(s, dict) or s.get("spec") != self.spec or not _button(state):
            return "INVALID_TARGET"
        self.total = s.get("cooldown_time")
        if (not _number(self.total) or self.total <= 0 or not _number(s.get("game_ts"))
                or type(s.get("used")) is not int or s["used"] != 0):
            return "ABILITY_UNAVAILABLE"
        if s.get("matched") is True:
            return "reinforcements_ready"
        if s.get("matched") is not False:
            return "stale_reinforcements"
        return None

    def check(self, state: dict, stopped: bool) -> str | None:
        s = state.get("reinforcement")
        if (state.get("guarded_reinforcements") is not True or not isinstance(s, dict)
                or type(s.get("used")) is not int or s["used"] != self.used
                or not _number(s.get("cooldown_time")) or s["cooldown_time"] != self.total
                or state.get("reinforcement_error")):
            return "stale_reinforcements"
        hit = s.get("hit")
        if self.cast_at_stop:
            return None if stopped and hit == self.hit else "stale_reinforcements"
        if not stopped:
            return None if hit is None and self.hit is None else "stale_reinforcements"
        lap = state["last_auto_pause"]
        if (not isinstance(hit, dict) or self.used >= self.order.max_actions
                or (lap.get("reason") == "reinforcements_ready" and lap.get("detail") != hit)
                or not all(type(hit.get(k)) is int for k in ("tick", "enemy_id", "count", "node_index", "path_index"))
                or hit["enemy_id"] <= 0 or not lap["tick"] <= hit["tick"] <= state["battle"]["tick"]
                or hit["path_index"] != self.order.path_index or hit["count"] < self.order.min_enemies
                or not self.order.node_min <= hit["node_index"] <= self.order.node_max
                or hit.get("condition") != self.order.condition
                or (self.order.condition == "blocked_ground"
                    and (type(hit.get("blocker_id")) is not int or hit["blocker_id"] <= 0))
                or (self.order.condition == "ground_intercept" and "blocker_id" in hit)
                or (self.hit is not None and self.hit != hit)
                or not _number(s.get("game_ts")) or _button(state).get("usable") is not True):
            return "stale_reinforcements"
        self.hit, self.game_ts = hit, s["game_ts"]
        return None

    def _confirmed_clock(self, evidence: dict) -> bool:
        return (type(evidence.get("used")) is int and evidence["used"] == self.used + 1
                and all(_number(evidence.get(k)) and evidence[k] == self.game_ts for k in ("game_ts", "start_ts"))
                and _number(evidence.get("cooldown_time")) and evidence["cooldown_time"] == self.total)

    def verify_receipt(self, response: dict) -> None:
        receipt = response["receipt"]
        target = response.get("target")
        cast = receipt.get("cast")
        if (response.get("action") != "cast_ability" or not _is_power2(response) or not isinstance(target, dict)
                or any(not _number(target.get(k)) or abs(target[k] - self.spec[k]) > .005001 for k in ("x", "y"))
                or not isinstance(cast, dict) or not _is_power2(cast) or not self._confirmed_clock(cast)
                or any(not _number(cast.get(k)) or cast[k] != self.spec[k] for k in ("x", "y"))
                or type(receipt.get("event_seq")) is not int
                or receipt.get("reinforcement_hit") != self.hit or not _cooling(response.get("ability"), self.total)):
            raise BridgeCommandError("UNSETTLED", "Reinforcement receipt did not prove a same-frame cooldown")

    def confirm(self, state: dict, receipt: dict) -> dict:
        s = state.get("reinforcement")
        if (state.get("paused") is not True or state.get("guarded_reinforcements") is not True
                or state.get("reinforcement_error") or not isinstance(s, dict)
                or s.get("hit") != self.hit or not self._confirmed_clock(s) or not _cooling(_button(state), self.total)
                or type(state.get("event_seq")) is not int or state["event_seq"] != receipt["event_seq"]
                or (state.get("battle") or {}).get("tick") != receipt["tick"]
                or state.get("simulation_ts") != receipt["tick_ts"]):
            raise BridgeCommandError("UNSETTLED", "Fresh board did not confirm reinforcement cooldown")
        self.used += 1
        self.cast_at_stop, self.unconfirmed = True, False
        return dict(cmd="cast_ability", status="cast_confirmed", tick=receipt["tick"],
                    trigger_tick=self.hit["tick"], trigger=self.hit, ability_id="power_2", slot=2,
                    x=self.order.x, y=self.order.y, used=self.used, game_ts=self.game_ts,
                    start_ts=s["start_ts"], cooldown_time=self.total)
