"""Strict purchase intents, native menu quotes and proof of a single FIFO step."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_QUEUE = 16
MAX_GOLD = 2_147_483_647
Gold = Annotated[int, Field(ge=0, le=MAX_GOLD)]
Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_]+$", max_length=128)]


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    holder_id: Name
    max_price: Gold = MAX_GOLD


class TowerPurchase(_Item):
    cmd: Literal["build_tower", "upgrade_tower"]
    template: Name


class PowerPurchase(_Item):
    cmd: Literal["buy_tower_power"]
    power: Name


Purchase = Annotated[TowerPurchase | PowerPurchase, Field(discriminator="cmd")]


class PurchaseQueue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: Literal["purchase_queue"]
    items: list[Purchase] = Field(min_length=1, max_length=MAX_QUEUE)
    reserve_gold: Gold = 0


def at_holder(state: dict, holder: str) -> dict | None:
    matches = [t for t in state.get("towers") or [] if t.get("holder_id") == holder]
    return matches[0] if len(matches) == 1 and type(matches[0].get("id")) is int else None


def _identity(tower: dict) -> tuple:
    return tuple(tower.get(k) for k in ("id", "template_name", "level", "build_name"))


def _animation(tower: dict) -> bool:
    return tower.get("constructing") is True or tower.get("type") == "build_animation"


def _rank(tower: dict, name: str) -> dict | None:
    options = [p for p in tower.get("power_options") or []
               if p.get("power") == name and p.get("action") == "upgrade_power"]
    return options[0] if len(options) == 1 else None


@dataclass(frozen=True)
class Quote:
    item: Purchase
    tower: dict
    option: dict | None  # No menu or price is assumed for a build animation.
    reserve: int

    @property
    def threshold(self) -> int:
        return self.option["price"] + self.reserve if self.option else 0

    def guard(self) -> dict:
        head = dict(cmd=self.item.cmd, holder_id=self.item.holder_id, id=self.tower["id"],
                    template_name=self.tower["template_name"])
        if self.option is None:
            return dict(head, build_name=self.tower["build_name"])
        opt = self.option
        head.update(level=self.tower["level"], action=opt["action"], price=opt["price"],
                    reserve_gold=self.reserve, max_price=self.item.max_price)
        if isinstance(self.item, PowerPurchase):
            return dict(head, power=self.item.power, power_level=opt["level"])
        return dict(head, template=opt["template"], target_template=opt["target_template"])

    def params(self) -> dict:
        params = {"tower_id": self.tower["id"], "holder_id": self.item.holder_id}
        if isinstance(self.item, PowerPurchase):
            return dict(params, power=self.item.power)
        return dict(params, template=self.option["template"])

    def matches_result(self, tower: dict) -> bool:
        if (tower.get("holder_id") != self.item.holder_id or type(tower.get("id")) is not int
                or self.option is None):
            return False
        # Native tower_upgrade carries spent through the construction entity,
        # but deliberately excludes the blocked foundation's unlock fee.
        if self.option["action"] != "tw_unblock":
            spent = self.tower.get("spent")
            if (type(spent) is not int or type(tower.get("spent")) is not int
                    or tower["spent"] != spent + self.option["price"]):
                return False
        if isinstance(self.item, PowerPurchase):
            rank = _rank(tower, self.item.power)
            return (_identity(tower) == _identity(self.tower) and rank is not None
                    and type(rank.get("level")) is int and rank["level"] == self.option["level"] + 1)
        if tower["id"] == self.tower["id"]:
            return False
        if _animation(tower):
            return (self.option["action"] == "tw_upgrade" and tower.get("template_name") == self.option["template"]
                    and tower.get("build_name") == self.option["target_template"])
        if tower.get("template_name") != self.option["target_template"]:
            return False
        if self.option["action"] == "tw_unblock":
            return tower.get("is_holder") is True and tower.get("blocked") is False
        return tower.get("is_holder") is False

    def settled(self, result: dict, receipt: dict, before: int) -> bool:
        opt = self.option
        income = receipt.get("gold_income", 0)
        if "gold_income" in receipt and (type(income) is not int or not 0 < income <= MAX_GOLD):
            return False
        if (not opt or result.get("settled") is not True or result.get("action") != self.item.cmd
                or type(result.get("cost")) is not int or result["cost"] != opt["price"]
                or type(receipt.get("gold_before")) is not int or receipt["gold_before"] != before
                or type(receipt.get("gold_after")) is not int or receipt["gold_after"] != before - opt["price"] + income
                or type(result.get("gold")) is not int or result["gold"] != receipt["gold_after"]
                or result.get("tick") != receipt["tick"] or not isinstance(result.get("tower"), dict)
                or not self.matches_result(result["tower"])):
            return False
        if isinstance(self.item, PowerPurchase):
            return (result.get("power") == self.item.power and type(result.get("new_level")) is int
                    and result["new_level"] == opt["level"] + 1)
        return (result.get("template") == opt["template"]
                and (self.item.cmd != "build_tower" or result.get("target_template") == opt["target_template"]))


class Purchases:
    """Invocation-local FIFO. Only the current head may bind a new menu option."""

    def __init__(self, order: PurchaseQueue):
        self.order = order
        self.index = 0
        self.current: Quote | None = None
        self.unconfirmed = False
        self._known: dict[str, dict] = {}

    def remaining(self) -> list[dict]:
        return [item.model_dump(exclude_unset=True) for item in self.order.items[self.index:]]

    def quote(self, state: dict) -> Quote | str | None:
        if self.index == len(self.order.items):
            return None
        item = self.order.items[self.index]
        tower = at_holder(state, item.holder_id)
        if not tower or not tower.get("template_name"):
            return "INVALID_TARGET"
        old = self._known.get(item.holder_id)
        if old and _identity(old) != _identity(tower):
            if (not _animation(old) or _animation(tower) or tower["id"] == old["id"]
                    or tower["template_name"] != old.get("build_name") or tower.get("is_holder") is not False):
                return "stale_target"
        self._known[item.holder_id] = tower
        if _animation(tower):
            if not tower.get("build_name") or tower.get("blocked"):
                return "INVALID_TARGET"
            self.current = Quote(item, tower, None, self.order.reserve_gold)
            return self.current
        holder, blocked = tower.get("is_holder"), tower.get("blocked")
        if type(holder) is not bool or type(blocked) is not bool or type(tower.get("level")) is not int:
            return "INVALID_TARGET"
        if blocked and not holder:
            return "TOWER_BLOCKED"
        if isinstance(item, PowerPurchase):
            opt = _rank(tower, item.power)
            if (holder or not opt or type(opt.get("level")) is not int or opt["level"] < 0
                    or type(opt.get("max_level")) is not int):
                return "INVALID_POWER"
            if opt.get("maxed") or opt["level"] >= opt["max_level"]:
                return "POWER_MAXED"
        else:
            build = item.cmd == "build_tower"
            if build and (not holder or blocked):
                return "HOLDER_BLOCKED" if holder else "NOT_A_HOLDER"
            if not build and holder and not blocked:
                return "IS_EMPTY_HOLDER"
            action = "tw_unblock" if holder and blocked else "tw_upgrade"
            locked = state["battle"].get("locked_towers") or []
            options = tower.get("build_options" if build else "upgrade_options") or []
            matches = [o for o in options if o.get("action") == action
                       and item.template in (o.get("template"), o.get("target_template"))]
            if item.template in locked or any(o.get(k) in locked for o in matches for k in ("template", "target_template")):
                return "TOWER_LOCKED" if build else "UPGRADE_LOCKED"
            if len(matches) != 1 or not matches[0].get("template") or not matches[0].get("target_template"):
                return "INVALID_BUILD_OPTION" if build else "INVALID_UPGRADE"
            opt = matches[0]
        if self.current and self.current.option:
            # A new price is fine. A different branch, entity or power rank is not.
            if any(self.current.option.get(k) != opt.get(k) for k in ("action", "template", "target_template", "level")):
                return "stale_target"
        if type(opt.get("price")) is not int or opt["price"] < 0:
            return "PRICE_UNKNOWN"
        if opt["price"] > item.max_price:
            return "price_limit"
        if type(state["battle"].get("gold")) is not int or state["battle"]["gold"] < 0:
            return "invalid_gold"
        self.current = Quote(item, tower, opt, self.order.reserve_gold)
        return self.current

    def confirm(self, state: dict, result: dict) -> dict | None:
        quote = self.current
        item = quote.item
        tower = at_holder(state, item.holder_id)
        receipt = result["receipt"]
        if (state.get("paused") is not True or not tower or not quote.matches_result(tower)
                or _identity(tower) != _identity(result["tower"])
                or state["battle"].get("tick") != receipt["tick"]
                or state.get("simulation_ts") != receipt["tick_ts"]
                or type(state.get("event_seq")) is not int or state["event_seq"] < receipt["event_seq"]
                or type(state["battle"].get("gold")) is not int
                or state["battle"].get("gold") != receipt["gold_after"]):
            return None
        self._known[item.holder_id] = tower
        self.index += 1
        self.current = None
        self.unconfirmed = False
        row = dict(item.model_dump(exclude_unset=True), cost=result["cost"], tick=receipt["tick"],
                   tower_id=tower["id"], gold_after=receipt["gold_after"])
        if "gold_income" in receipt:
            row["gold_income"] = receipt["gold_income"]
        if isinstance(item, PowerPurchase):
            row["new_level"] = result["new_level"]
        return row
