"""One explicit, hero-specific retreat and the evidence required to accept it."""

from __future__ import annotations

from math import isfinite
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from tactics.bridge_client import BridgeCommandError
from tactics.purchases import Name, at_holder


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class RetreatPoint(_Strict):
    x: FiniteFloat
    y: FiniteFloat


class RetreatTower(_Strict):
    near_tower: Name
    offset: Literal["front", "center", "back"]
    path_index: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def check_path(self):
        if self.path_index is not None and self.offset == "center":
            raise ValueError("path_index requires front or back")
        return self


class HeroRetreat(_Strict):
    type: Literal["hero_retreat"]
    hero_id: int = Field(gt=0)
    hp_lte: FiniteFloat = Field(gt=0, lt=1)
    to: RetreatPoint | RetreatTower
    max_actions: int = Field(ge=1, le=1)


def _finite(n) -> bool:
    return type(n) in (int, float) and isfinite(n)


def _same_point(a, b, tolerance=1e-9) -> bool:
    return isinstance(a, dict) and isinstance(b, dict) and all(
        _finite(a.get(k)) and _finite(b.get(k)) and abs(a[k] - b[k]) <= tolerance for k in ("x", "y")
    )


class Retreat:
    def __init__(self, order: HeroRetreat):
        self.order = order
        self.spec = order.model_dump(exclude_none=True)
        self.target = None
        self.hit = None
        self.done = self.unconfirmed = False

    @property
    def pending(self) -> bool:
        return self.hit is not None and not self.done

    def _hero(self, state: dict) -> dict | None:
        rows = [h for h in state.get("heroes") or [] if h.get("id") == self.order.hero_id]
        if len(rows) != 1:
            return None
        h = rows[0]
        if (type(h["id"]) is int and h.get("template_name") == self.target.get("template_name")
                and h.get("dead") is False and not h.get("is_clone") and "revive_remaining_sec" not in h
                and all(_finite(h.get(k)) and h[k] > 0 for k in ("hp", "hp_max"))):
            return h
        return None

    def bind(self, state: dict) -> str | None:
        if state.get("guarded_retreat") is not True:
            raise BridgeCommandError("GUARD_UNAVAILABLE", "Reload the Lua bridge before using hero_retreat")
        if state.get("retreat_error"):
            return state["retreat_error"]
        t = self.target = state.get("retreat_target")
        if (not isinstance(t, dict) or not _finite(t.get("x")) or not _finite(t.get("y"))
                or type(t.get("hero_id")) is not int or t["hero_id"] != self.order.hero_id or not t.get("template_name")):
            return "INVALID_TARGET"
        h = self._hero(state)
        if not h:
            return "INVALID_TARGET"
        if h["hp"] / h["hp_max"] <= self.order.hp_lte:
            return "hero_low_hp"
        dest = self.order.to
        if isinstance(dest, RetreatTower):
            holder = dest.near_tower
            if holder.startswith(("T", "t")):
                holder = holder[1:]
            tower = at_holder(state, holder)
            if (not tower or type(t.get("tower_id")) is not int or t["tower_id"] != tower["id"]
                    or t.get("holder_id") != holder
                    or not _same_point(tower.get("pos"), dict(x=t.get("tower_x"), y=t.get("tower_y")), .005001)
                    or t.get("offset") != dest.offset or not t.get("anchor_source")
                    or (dest.path_index and t.get("path_index") != dest.path_index)):
                return "INVALID_TARGET"
        elif not _same_point(t, self.spec["to"]):
            return "INVALID_TARGET"
        return None

    def guard(self) -> dict:
        return dict(self.spec, target=self.target, done=self.done)

    def check(self, state: dict, low_stop: bool) -> str | None:
        h = self._hero(state)
        if not h or state.get("guarded_retreat") is not True:
            return "INVALID_TARGET"
        if self.done:
            if low_stop and state.get("retreat_hit") != self.hit:
                return "stale_retreat"
            return None
        if "holder_id" in self.target:
            tower = at_holder(state, self.target["holder_id"])
            if not tower or tower["id"] != self.target["tower_id"]:
                return "stale_target"
        # A low sample alone never authorizes a write. Require the native edge
        # and the matching current frame, including a secondary settlement hit.
        hit = state.get("retreat_hit")
        low = h["hp"] / h["hp_max"] <= self.order.hp_lte
        if low_stop or low or hit is not None:
            lap = state.get("last_auto_pause")
            if (not isinstance(lap, dict) or type(lap.get("tick")) is not int or not isinstance(lap.get("reason"), str)
                    or not low_stop or not low or not isinstance(hit, dict) or hit.get("hero_id") != h["id"]
                    or type(hit.get("tick")) is not int or type(hit.get("hero_id")) is not int
                    or (lap["reason"] == "hero_low_hp" and lap.get("detail") != hit)
                    or not lap["tick"] <= hit["tick"] <= state["battle"]["tick"]
                    or not _finite(hit.get("hp")) or not _finite(hit.get("hp_max"))
                    or hit["hp_max"] <= 0 or not 0 < hit["hp"] / hit["hp_max"] <= self.order.hp_lte):
                return "stale_retreat"
            if self.hit is not None and hit != self.hit:
                return "stale_retreat"
            self.hit = hit
        return None

    def verify_receipt(self, response: dict) -> None:
        receipt = response["receipt"]
        if (response.get("action") != "move_hero" or type(response.get("hero_id")) is not int
                or response["hero_id"] != self.order.hero_id or type(receipt.get("hero_id")) is not int
                or response.get("template_name") != self.target["template_name"]
                or receipt["hero_id"] != self.order.hero_id or receipt.get("retreat_hit") != self.hit
                or ("holder_id" in self.target and (response.get("near_tower") != "T" + self.target["holder_id"]
                    or any(response.get(k) != self.target.get(k) for k in ("offset", "path_index", "anchor_source"))))
                or not _same_point(receipt.get("rally_pos"), self.target)
                or not _same_point(response.get("rally_pos"), self.target, .005001)):
            raise BridgeCommandError("UNSETTLED", "Move receipt did not confirm the bound destination")

    def confirm(self, state: dict, receipt: dict) -> dict:
        h = self._hero(state)
        if (not h or state.get("paused") is not True or (state.get("battle") or {}).get("tick") != receipt["tick"]
                or state.get("retreat_hit") != receipt["retreat_hit"] or self.check(state, True)
                or state.get("simulation_ts") != receipt["tick_ts"] or state.get("event_seq") != receipt["event_seq"]
                or not _same_point(state.get("retreat_rally"), self.target)
                or not _same_point(h.get("rally_pos"), self.target, .005001)):
            raise BridgeCommandError("UNSETTLED", "Fresh board did not confirm the hero rally point")
        self.done, self.unconfirmed = True, False
        return dict(cmd="move_hero", hero_id=h["id"], tick=receipt["tick"], trigger_tick=self.hit["tick"],
                    rally_pos=h["rally_pos"], status="move_accepted")
