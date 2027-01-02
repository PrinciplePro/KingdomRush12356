"""Per-run blackbox recorder and deterministic post-battle failure/leak attribution.

All outputs are written to a configurable `data_dir` (default: `<repo>/runs/`, gitignored)
and NEVER touch Kingdom Rush save files.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tactics.common import HEAVY_ARMOR, pick, top_threats, tower_slot
from tactics.notes import build_loadout_fingerprint, merge_enemy_sighting
from tactics.topology import attack_ellipses, covering_towers

DEFAULT_RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"
RECENT_ACTION_SEC = 5
RESOURCE_WINDOW_SEC = 12
IDLE_GOLD = 100
# Event -> (root cause, reported fields)
LOSS_EVENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "hero_died": ("HERO_DIED_DURING_BATTLE", ("hero_id", "template_name")),
    "tower_blocked": ("TOWER_BLOCKED_DURING_BATTLE", ("tower_id", "holder_id", "template_name", "block_info")),
    "tower_destroyed": ("TOWER_DESTROYED_BY_BOSS", ("tower_id", "holder_id", "template_name")),
}


def _hero_snapshot(hero: dict[str, Any]) -> dict[str, Any]:
    out = pick(hero, "id", "template_name", "level", "xp", "xp_pct", "hp", "hp_max", "state", "pos",
                "is_clone", "xp_stalled_sec", "no_contact_sec", "recent_support")
    active = [
        pick(s, "name", "ready", "cooldown_remaining") for s in hero.get("skills") or []
        if s.get("kind") == "active" and ("ready" in s or "cooldown_remaining" in s)
    ]
    if active:
        out["skills"] = active
    return out


def _leak_tags(leak: dict[str, Any]) -> list[str]:
    """The original hard rules, evaluated per leak."""
    return [
        tag
        for hit, tag in (
            (leak["lives_cost"] >= 5, "BOSS_MULTI_LIFE_LEAK"),
            (leak["flying"], "FLYING_LEAK"),
            (leak["armor"] >= HEAVY_ARMOR, "HIGH_ARMOR_LEAK"),
            (leak["magic_armor"] >= HEAVY_ARMOR, "HIGH_MAGIC_ARMOR_LEAK"),
            (leak["idle_gold"] >= IDLE_GOLD, "IDLE_GOLD_AT_LEAK"),
            (leak.get("ready_air_abilities", leak["ready_abilities"]), "UNUSED_ABILITIES_AT_LEAK"),
        )
        if hit
    ]


def _leak_breakdown(leaks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_wave: dict[str, int] = {}
    by_path: dict[str, int] = {}
    by_enemy: dict[str, dict[str, Any]] = {}
    for leak in leaks:
        wave, path, cost = leak["wave"], leak["path_index"], leak["lives_cost"]
        by_wave[str(wave)] = by_wave.get(str(wave), 0) + cost
        path_key = str(path) if path is not None else "unknown"
        by_path[path_key] = by_path.get(path_key, 0) + cost
        enemy = by_enemy.setdefault(leak["template_name"], {
            "count": 0, "lives_lost": 0, "armor": leak["armor"], "magic_armor": leak["magic_armor"],
            "flying": leak["flying"], "waves": [],
        })
        enemy["count"] += 1
        enemy["lives_lost"] += cost
        if wave not in enemy["waves"]:
            enemy["waves"].append(wave)
    return {"leaks_by_wave": by_wave, "leaks_by_path": by_path, "leaks_by_enemy": by_enemy}


class BlackboxRecorder:
    """Records actions, Lua telemetry events, observed enemies, and generates hard-fact attribution."""

    def __init__(
        self,
        *,
        game_id: str = "unknown",
        level_idx: int = 0,
        level_mode: int = 1,
        level_difficulty: int = 2,
        data_dir: Path | str | None = None,
    ) -> None:
        self.game_id = str(game_id)
        self.level_idx = int(level_idx)
        self.level_mode = int(level_mode)
        self.level_difficulty = int(level_difficulty)
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_RUNS_DIR
        self.started_at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._run_path: Path | None = None

        self.observed_enemies: dict[str, dict[str, Any]] = {}
        self.observed_waves: dict[str, dict[str, Any]] = {}
        self._seen_enemy_ids: set[Any] = set()
        self._wave: int | None = None
        self._observed_start = False
        self._locked: set[str] | None = None
        self.mechanics: dict[str, Any] = {}
        self.formation: dict[str, Any] = {}
        self._first_cooldowns: dict[tuple[str, str], float] = {}
        self._windows: dict[str, dict[str, Any]] = {}
        self._observations: dict[tuple, dict[str, Any]] = {}
        self._last_built_towers: list[dict[str, Any]] | None = None
        self._leak_tower_snapshots: dict[int, list[dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []
        self._seen_event_seqs: set[int] = set()
        self.actions: list[dict[str, Any]] = []
        self.execute_configs: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.dropped_events = 0
        self.outcome: dict[str, Any] | None = None
        self.last_battle_meta: dict[str, Any] = {}
        self.initial_loadout: dict[str, Any] | None = None
        self.adjustments: list[str] = []

    @property
    def key(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id, "level_idx": self.level_idx,
            "level_mode": self.level_mode, "level_difficulty": self.level_difficulty,
        }

    @property
    def has_progress(self) -> bool:
        """An order, an advance or an in-wave event. Merely opening a stage is not a run."""
        return bool(self.actions or self.decisions or any((ev.get("wave") or 0) > 0 for ev in self.events))

    def record_state(self, state: dict[str, Any]) -> None:
        self.dropped_events = max(self.dropped_events, int(state.get("dropped_events") or 0))
        if state.get("game"):
            self.game_id = str(state["game"])
        battle = state.get("battle")
        if isinstance(battle, dict):
            if battle.get("level_idx") is not None:
                self.level_idx = int(battle["level_idx"])
            if battle.get("level_mode") is not None:
                self.level_mode = int(battle["level_mode"])
            if battle.get("level_difficulty") is not None:
                self.level_difficulty = int(battle["level_difficulty"])
            self.last_battle_meta = {
                "wave_group_number": battle.get("wave_group_number", 0),
                "wave_group_total": battle.get("wave_group_total", 0),
                "lives": battle.get("lives", 0),
                "gold": battle.get("gold", 0),
                "tick": battle.get("tick", 0),
                "tick_ts": battle.get("tick_ts", 0),
            }
            if battle.get("game_outcome") is not None:
                self.outcome = battle["game_outcome"]

            self.record_poll(state)

        if isinstance(state.get("towers"), list):
            built: list[dict[str, Any]] = []
            for t in state["towers"]:
                if not isinstance(t, dict) or t.get("is_holder"):
                    continue
                built.append(
                    {
                        "slot": f"T{tower_slot(t)}",
                        "template": t.get("template_name"),
                        "level": t.get("level"),
                    }
                )
            self._last_built_towers = built

    def record_poll(self, state: dict[str, Any]) -> None:
        """Sample intermediate execute frames too, without retaining entire frames."""
        battle = state["battle"]
        wave = int(battle.get("wave_group_number") or 0)
        if self.initial_loadout is None:
            self.initial_loadout = build_loadout_fingerprint(state)
        elif not self.initial_loadout["heroes"] and any(not h.get("is_clone") for h in state.get("heroes") or []):
            self.initial_loadout = build_loadout_fingerprint(state, first_deployment=True)

        if "locked_towers" in battle:
            locked = set(battle["locked_towers"] or [])
            if wave == 0:
                self.mechanics.setdefault("initial_locked_towers", sorted(locked))
            if self._locked is not None:
                for name in sorted(self._locked - locked):
                    self.mechanics.setdefault("tower_unlocks", {})[name] = {
                        "wave": wave, **pick(battle, "tick"),
                    }
            self._locked = locked
        for item in state.get("interactables") or []:
            if item.get("kind") == "map_mechanic" and item.get("template_name"):
                pos = item.get("pos") or {}
                places = self.mechanics.setdefault("interactables", {}).setdefault(item["template_name"], [])
                if pos not in places:
                    places.append(pos)

        self.record_enemies(state)
        self._record_towers(state)
        self._record_windows(state, wave)

    def record_enemies(self, state: dict[str, Any]) -> None:
        """Each ID belongs to its first sighting, even across paths and early calls."""
        battle = state.get("battle") or {}
        wave = int(battle.get("wave_group_number") or 0)
        if wave != self._wave:
            consecutive = self._wave is not None and self._wave + 1 == wave
            if consecutive and self._observed_start and str(self._wave) in self.observed_waves:
                self.observed_waves[str(self._wave)].pop("partial", None)
            self._wave, self._observed_start = wave, consecutive
        for e in state.get("enemies") or []:
            name = e.get("template_name")
            if not name:
                continue
            # A first sighting may be mid-control or in an invulnerable spawn
            # phase. Keep sampling verified facts even after counting this ID.
            merge_enemy_sighting(self.observed_enemies.setdefault(name, {}), e, wave)
            eid = e.get("id")
            if eid is None or eid in self._seen_enemy_ids:
                continue
            self._seen_enemy_ids.add(eid)
            if wave <= 0:
                continue
            sample = self.observed_waves.setdefault(str(wave), {
                "basis": "first_seen", "by_path": {}, "partial": True,
            })
            pi = e.get("path_index")
            counts = sample["by_path"].setdefault(str(pi) if pi is not None else "unknown", {})
            counts[name] = counts.get(name, 0) + 1
        if (self._observed_start and str(wave) in self.observed_waves
                and (battle.get("game_outcome") or {}).get("victory")):
            self.observed_waves[str(wave)].pop("partial", None)

    def _record_towers(self, state: dict[str, Any]) -> None:
        towers = state.get("towers") or []
        for t in towers:
            slot = tower_slot(t)
            special = t.get("special_holder") or t.get("special_options") or "repair_cost" in (t.get("card") or {})
            fact = None
            if special and slot is not None:
                fact = self.mechanics.setdefault("special_towers", {}).setdefault(f"T{slot}", {})
                fact["holder" if t.get("special_holder") else "target"] = t.get("template_name")
                if t.get("special_options"):
                    fact["actions"] = [pick(o, "action", "soldier", "attack_index", "price", "soldiers_max")
                                       for o in t["special_options"]]
            options = (t.get("build_options") or []) + (t.get("upgrade_options") or [])
            for source in [t, *options]:
                card = source.get("card") or {}
                if not card and fact is None:
                    continue
                for name, power in (card.get("powers") or {}).items():
                    cd = (power.get("stats") or {}).get("cooldown_sec")
                    if isinstance(cd, list):
                        cd = cd[0] if cd else None
                    if (power.get("first_full_cooldown") is True and isinstance(cd, (int, float))
                            and cd > 0 and card.get("template")):
                        self._first_cooldowns[card["template"], name] = cd
                if fact is None:
                    continue
                if card.get("template"):
                    fact["target"] = card["template"]
                if t.get("special_holder") and source is not t:
                    fact["target"] = source.get("target_template") or source.get("template")
                    if source.get("price") is not None:
                        fact["repair_cost"] = source["price"]
                fact.update(pick(card, "repair_cost", "capacity", "activation", "auto_replenish"))
                if card.get("hires"):
                    fact["hires"] = [pick(h, "template", "price", "total_at_capacity") for h in card["hires"]]
                if card.get("paid_attacks"):
                    fact["paid_attacks"] = [pick(a, "index", "price") for a in card["paid_attacks"]]
                if card.get("powers"):
                    fact["power_prices"] = {k: p["prices"] for k, p in card["powers"].items() if p.get("prices")}

        battle = state.get("battle") or {}
        wave = battle.get("wave_group_number")
        if (not wave or battle.get("tick") is None or state.get("gui_hidden")
                or not state.get("enemies") or battle.get("game_outcome")):
            return
        moment = {"wave": wave, **pick(battle, "tick", "tick_ts")}
        fire = attack_ellipses(towers)
        rallies = {}
        built = {}
        for t in towers:
            holder = tower_slot(t)
            if t.get("is_holder") or t.get("constructing") or holder is None:
                continue
            slot = f"T{holder}"
            if t.get("template_name"):
                built[slot] = t["template_name"]
            pos = t.get("rally_pos") or {}
            if (not t.get("can_rally") or t.get("blocked")
                    or pos.get("x") is None or pos.get("y") is None):
                continue
            rallies[slot] = dict(pos)
            if fire and not covering_towers(fire, pos["x"], pos["y"]):
                self._observations.setdefault(("RALLY_OUTSIDE_FIRE", slot), {
                    "kind": "RALLY_OUTSIDE_FIRE", **moment, "slot": slot, "pos": dict(pos),
                    "checked": [item[0] for item in fire],
                })
        heroes = [pick(h, "id", "pos") for h in state.get("heroes") or [] if h.get("pos") and not h.get("is_clone")]
        if built or rallies or heroes:
            self.formation = {**moment, "towers": built, "rallies": rallies, "heroes": heroes}

    def _record_windows(self, state: dict[str, Any], wave: int) -> None:
        battle = state["battle"]
        now = battle.get("tick_ts")
        if (not wave or now is None or battle.get("tick") is None or state.get("gui_hidden")
                or not state.get("enemies") or battle.get("game_outcome")):
            self._windows.clear()
            return
        moment = {"wave": wave, "tick": battle["tick"], "tick_ts": now}
        for h in state.get("heroes") or []:
            if h.get("is_clone") or h.get("dead") or h.get("id") is None:
                continue
            # Keep the largest directly sampled bridge reading. Never add up
            # separate stops or infer inactivity from time between snapshots.
            contact_gap = h.get("no_contact_sec") or 0
            key = ("HERO_NO_CONTACT", h["id"])
            if contact_gap >= 12 and contact_gap > self._observations.get(key, {}).get("duration_sec", 0):
                self._observations[key] = {"kind": key[0], **moment, "hero_id": h["id"],
                                           "duration_sec": contact_gap, **pick(h, "state", "recent_support")}
            gap = h.get("xp_stalled_sec")
            if not gap or not (h.get("progression") or {}).get("can_level_in_stage"):
                continue
            key = ("HERO_XP_STALLED", h["id"])
            if gap > self._observations.get(key, {}).get("duration_sec", 0):
                self._observations[key] = {"kind": key[0], **moment, "hero_id": h["id"], "duration_sec": gap}

        # Report only sampled windows, never infer continuity across a gap in polling.
        active = {a["id"] for a in state.get("abilities") or []
                  if a.get("id") and a.get("usable", a.get("ready")) is True}
        gold = battle.get("gold")
        if gold is not None and gold >= IDLE_GOLD:
            active.add("gold")
        for name in list(self._windows):
            window = self._windows[name]
            if (name not in active or not 0 <= now - window["last_ts"] <= 1
                    or (name == "gold" and gold < window["last_gold"])):
                del self._windows[name]
        for name in sorted(active):
            window = self._windows.setdefault(name, {
                "start_tick": moment["tick"], "start_ts": now, "samples": 0, "start_gold": gold,
            })
            if now == window.get("last_ts"):
                continue
            window.update(last_ts=now, last_gold=gold, samples=window["samples"] + 1)
            elapsed = round(now - window["start_ts"], 2)
            kind = "HIGH_GOLD_WINDOW" if name == "gold" else "ABILITY_READY_WINDOW"
            key = (kind, name)
            if elapsed >= RESOURCE_WINDOW_SEC and elapsed > self._observations.get(key, {}).get("duration_sec", 0):
                self._observations[key] = {
                    "kind": kind, **moment, **pick(window, "start_tick", "samples"), "duration_sec": elapsed,
                    **({"min_gold": window["start_gold"], "end_gold": gold} if name == "gold" else {"ability_id": name}),
                }

    def record_events(self, events: list[dict[str, Any]]) -> int:
        added = 0
        for ev in events:
            seq = ev.get("seq")
            if isinstance(seq, int):
                if seq in self._seen_event_seqs:
                    continue
                self._seen_event_seqs.add(seq)
            self.events.append(ev)
            ev_idx = len(self.events) - 1
            added += 1
            if ev.get("type") == "enemy_leaked" and self._last_built_towers is not None:
                self._leak_tower_snapshots[ev_idx] = [dict(t) for t in self._last_built_towers]
            if ev.get("type") == "game_outcome":
                data = ev.get("data") or {}
                if isinstance(data.get("outcome"), dict):
                    self.outcome = data["outcome"]
        return added

    def record_action(
        self,
        cmd: str,
        params: dict[str, Any] | None,
        *,
        ok: bool,
        wave: int | None = None,
        tick: int | None = None,
        error_code: str | None = None,
        receipt: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        trigger: dict[str, Any] | None = None,
    ) -> None:
        result = result or {}
        receipt = receipt or {}
        if trigger is not None:
            if ok and not receipt:
                error_code = error_code or "RECEIPT_UNAVAILABLE"
                result = {**result, "settlement": "unknown"}
            ok = (ok and error_code is None and result.get("settled") is not False
                  and result.get("settlement") not in ("pending", "unknown")
                  and not any(result.get(k) for k in ("head_unconfirmed", "move_unconfirmed", "cast_unconfirmed")))
            if not ok and result.get("settled") is True:
                # A native debit alone cannot prove a purchase on the fresh board.
                result = dict(result)
                result.pop("settled")
        if result.get("settlement") == "unknown":
            self._windows.clear()
        if ok and cmd == "cast_ability":
            ability = result.get("ability_id") or (params or {}).get("ability_id")
            if ability in self._windows:
                self._windows.pop(ability)
            else:
                # An older slot-only receipt has no unambiguous ability ID.
                self._windows = {k: v for k, v in self._windows.items() if k == "gold"}
        # A confirmed purchase interrupts idle gold even if a simultaneous
        # bounty offsets the entire debit.
        paid = trigger is not None and ok and "gold_income" in receipt and type(result.get("cost")) is int and result["cost"] > 0
        if paid or (type(receipt.get("gold_before")) in (int, float) and type(receipt.get("gold_after")) in (int, float)
                    and receipt["gold_after"] < receipt["gold_before"]):
            self._windows.pop("gold", None)
        purchase = {}
        if ok and cmd == "buy_tower_power" and result.get("new_level") == 1 and result.get("settled") is True:
            tower = result.get("tower") or {}
            power = result.get("power") or (params or {}).get("power")
            cd = self._first_cooldowns.get((tower.get("template_name"), power))
            if cd:
                purchase = {"first_cooldown_sec": cd, "power": power, "tower_id": tower.get("id")}
        # Legacy rows without a source remain act() orders. Only automatic
        # writes include the original stop and the native settlement evidence.
        automatic = {}
        if trigger is not None:
            automatic = {
                "source": "standing_order", "trigger_reason": trigger["reason"], "trigger_tick": trigger["tick"],
                "receipt": receipt or None,
                **pick(trigger, "other_pause_reasons"),
                **pick(result, "head_unconfirmed", "move_unconfirmed"),
                **pick(result, "clicks_applied", "target_holder_id", "target_tower_blocked", "target_tower_releasing",
                       "still_clickable", "early_stopped", "paused"),
            }
            if ok and cmd == "click_entity":
                automatic["status"] = "releasing" if result.get("target_tower_releasing") is True else "cleared"
            if cmd == "cast_ability":
                automatic.update(pick(trigger, "pause_reason", "pause_tick", "reinforcement_hit"))
                automatic.update(pick(result, "ability_id", "slot", "target", "cast_unconfirmed"))
                if ok:
                    automatic["status"] = "cast_confirmed"
            if cmd == "move_hero":
                automatic.update(pick(trigger, "pause_reason", "pause_tick"))
                automatic.update(pick(result, "hero_id", "rally_pos", "near_tower", "offset", "path_index"))
                if ok:
                    automatic["status"] = "move_accepted"
        self.actions.append(
            {
                "cmd": cmd,
                "params": params or {},
                "ok": bool(ok),
                "wave": wave if wave is not None else self.last_battle_meta.get("wave_group_number", 0),
                "tick": tick if tick is not None else self.last_battle_meta.get("tick", 0),
                "error_code": error_code,
                **pick(receipt, "tick", "tick_ts", "wave", "gold_before", "gold_after", "event_seq"),
                **pick(result, "settled", "settlement", "expected_cost", "cost", "pulse_ticks", "new_level"),
                **purchase,
                **automatic,
            }
        )

    def record_execute(self, config: dict[str, Any], reason: str, state: dict[str, Any] | None,
                       *, settlement_pause: dict | None = None) -> None:
        """One stop per advance. Keep only scalar evidence and zero-based references."""
        if config not in self.execute_configs:
            self.execute_configs.append(config)
        config_index = self.execute_configs.index(config)
        if state is None:
            decision = {"config": config_index, "stop_reason": reason, "snapshot_unavailable": True}
            if settlement_pause and config.get("standing_orders"):
                decision.update(settlement_pause)
            self.decisions.append(decision)
            return
        battle = state.get("battle") or {}
        tick = battle.get("tick")
        lap = state.get("last_auto_pause") or {}
        # The executor alone can attest to a stop spanning multiple ticks.
        # Keep tick/event_seq at handoff so earlier losses cannot use later evidence.
        settled = (settlement_pause is not None and config.get("standing_orders")
                   and lap.get("tick") == settlement_pause["pause_tick"])
        auto = lap.get("reason") and (lap.get("tick", tick) == tick or settled)
        if config.get("standing_orders") and reason == "stale_pause":
            auto = False
        decision = {
            "config": config_index,
            "pause_reason": lap["reason"] if auto else reason,
            "wave": battle.get("wave_group_number"),
            **pick(battle, "tick", "tick_ts", "lives", "gold"),
            **pick(state, "event_seq"),
            "heroes": [_hero_snapshot(h) for h in state.get("heroes") or []],
            "abilities": [
                pick(a, "id", "ready" if "ready" in a else "usable", "cooldown_remaining", "unusable_reason", "can_hit_air")
                for a in state.get("abilities") or []
            ],
        }
        if reason != decision["pause_reason"]:
            decision["stop_reason"] = reason
        if auto and lap.get("detail"):
            decision["detail"] = lap["detail"]
        others = state.get("other_pause_reasons")
        if auto and settled:
            decision["pause_tick"] = settlement_pause["pause_tick"]
            others = settlement_pause["other_pause_reasons"]
        if auto and others:
            decision["other_pause_reasons"] = others
        threats = top_threats(state, 3)
        if threats:
            decision["threats"] = [
                pick(e, "id", "template_name", "path_index", "nodes_to_goal", "hp", "blocked", "stunned",
                      "pos", "speed", "effective_speed", "flying", "eta_sec", "dodge", "aa_window_sec")
                for e in threats
            ]
        same_tick = [e["seq"] for e in self.events if "seq" in e and e.get("tick") == tick]
        if same_tick:
            decision["event_seqs"] = same_tick
        if decision["pause_reason"] == "life_lost":
            # The native leak signal can precede the pause poll by several ticks.
            start_seq = self.decisions[-1].get("event_seq", 0) if self.decisions else 0
            losses = [e for e in self.events if e.get("type") == "enemy_leaked" and e.get("seq", 0) > start_seq]
            if losses:
                decision["loss_seqs"] = [e["seq"] for e in losses]
            else:
                decision["before_loss"] = self._before_loss({"tick": tick})
        self.decisions.append(decision)

    def _before_loss(self, event: dict[str, Any]) -> dict[str, list[int]]:
        # A rescue ordered after the leak can have the very same paused tick.
        def prior(row: dict[str, Any]) -> bool:
            if row.get("snapshot_unavailable") and "pause_tick" not in row:
                return False
            if row.get("event_seq") is not None and event.get("seq") is not None:
                return row["event_seq"] < event["seq"]
            return (row.get("tick") or 0) < (event.get("tick") or 0)

        stops = [i for i, d in enumerate(self.decisions) if prior(d)]
        warnings = [
            i for i in stops if self.decisions[i]["pause_reason"] == "leak_danger"
            or "leak_danger" in self.decisions[i].get("other_pause_reasons", [])
        ]
        return {
            "decisions": stops[-3:],
            "warnings": warnings[-2:],
            "actions": [i for i, a in enumerate(self.actions) if prior(a)][-5:],
        }

    def _leak_observations(
        self, leak: dict[str, Any], unmatched: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """Link evidence by event ordering first, then check actual simulation time."""
        rows = []
        moment = pick(leak, "seq", "wave", "tick", "tick_ts", "enemy_id", "path_index")
        if unmatched and leak["template_name"] not in ("unknown", "unknown_lives_drop"):
            row = {"kind": "LOCAL_LEAK", **moment, **pick(unmatched, "template_name", "armor", "magic_armor")}
            for index in reversed(leak["before_loss"]["decisions"]):
                match = next((e for e in self.decisions[index].get("threats", [])
                              if e.get("id") is not None and e["id"] == leak.get("enemy_id")), None)
                if match:
                    row.update(decision=index, **pick(match, "speed", "effective_speed"))
                    break
            rows.append(row)
        for index in leak["before_loss"]["actions"]:
            action = self.actions[index]
            if "tick_ts" not in action or "tick_ts" not in leak:
                continue
            elapsed = round(leak["tick_ts"] - action["tick_ts"], 3)
            if not 0 <= elapsed <= RECENT_ACTION_SEC:
                continue
            evidence = {**moment, "action": index, "cmd": action["cmd"], "elapsed_sec": elapsed}
            if not action["ok"] and action.get("error_code") and action.get("settlement") != "unknown":
                rows.append({"kind": "FAILED_ACTION_BEFORE_LEAK", **evidence, "error_code": action["error_code"]})
            elif action.get("first_cooldown_sec", 0) > elapsed:
                rows.append({"kind": "RECENT_FIRST_COOLDOWN_PURCHASE", **evidence,
                             **pick(action, "power", "tower_id", "first_cooldown_sec")})
        return rows

    def _leak_entry(self, index: int, ev: dict[str, Any]) -> dict[str, Any]:
        d = ev.get("data") or {}
        entry: dict[str, Any] = {
            **pick(ev, "seq", "tick_ts"),
            **pick(d, "enemy_id"),
            "before_loss": self._before_loss(ev),
            "wave": int(ev.get("wave") or 0),
            "tick": ev.get("tick", 0),
            "path_index": d.get("path_index"),
            "template_name": str(d.get("template_name") or "unknown"),
            "lives_cost": int(d.get("lives_cost") or 1),
            "armor": float(d.get("armor") or 0.0),
            "magic_armor": float(d.get("magic_armor") or 0.0),
            "flying": bool(d.get("flying")),
            "idle_gold": int(d.get("idle_gold") or 0),
            "ready_abilities": list(d.get("ready_abilities") or []),
        }
        if entry["flying"]:
            # Preserve the raw signal. A legacy event has no reinforcement
            # template or ultimate targeting proof. Only the common first
            # spell is known to hit air across all three supported titles.
            air = d.get("ready_air_abilities", ["power_1"])
            entry["ready_air_abilities"] = [a for a in entry["ready_abilities"] if a in (air or [])]
        if index in self._leak_tower_snapshots:
            entry["towers_at_leak"] = [dict(t) for t in self._leak_tower_snapshots[index]]
        elif isinstance(d.get("towers_at_leak"), list):
            entry["towers_at_leak"] = list(d["towers_at_leak"])
        return entry

    def _result(self) -> dict[str, Any]:
        lives_left = self.last_battle_meta.get("lives", 0)
        if isinstance(self.outcome, dict):
            if self.outcome.get("victory") is True:
                return {
                    "outcome": "victory", "stars": int(self.outcome.get("stars") or 0),
                    "lives_left": int(self.outcome.get("lives_left") or lives_left),
                }
            if self.outcome.get("victory") is False or self.outcome.get("raw") == "defeat":
                return {"outcome": "defeat", "stars": 0, "lives_left": 0}
        return {"outcome": "in_progress", "stars": 0, "lives_left": lives_left}

    def analyze(self) -> dict[str, Any]:
        """Produce deterministic, hard-fact post-battle attribution."""
        leaks: list[dict[str, Any]] = []
        losses: dict[str, list[dict[str, Any]]] = {kind: [] for kind in LOSS_EVENTS}
        root_causes: list[str] = []
        diagnostics = list(self._observations.values())
        waves = {key: dict(sample) for key, sample in self.observed_waves.items()}

        for index, ev in enumerate(self.events):
            etype = ev.get("type")
            d = ev.get("data") or {}
            wave = int(ev.get("wave") or 0)
            timed = ev.get("wave") is not None and ev.get("tick") is not None
            tags: list[str] = []
            if etype == "wave_start" and d.get("called_early") and str(wave) in waves:
                # The signal can arrive before or after the first on-board sighting.
                waves[str(wave)]["called_early"] = True
            elif etype == "enemy_leaked":
                leak = self._leak_entry(index, ev)
                leaks.append(leak)
                tags = _leak_tags(leak)
                if timed:
                    diagnostics.extend(self._leak_observations(leak, None if tags else d))
            elif etype == "hero_level_up":
                if timed and not d.get("is_clone") and d.get("hero_id") is not None and d.get("lv") is not None:
                    diagnostics.append({
                        "kind": "HERO_LEVEL_UP", **pick(ev, "wave", "tick", "tick_ts", "seq"),
                        **pick(d, "hero_id", "template_name", "old_lv", "lv"),
                    })
            elif etype in LOSS_EVENTS:
                tag, fields = LOSS_EVENTS[etype]
                row = {"wave": wave, "tick": ev.get("tick", 0), **{key: d.get(key) for key in fields}}
                if etype == "tower_destroyed":
                    row["spent"] = int(d.get("spent") or 0)
                losses[etype].append(row)
                tags = [tag]
            root_causes.extend(tag for tag in tags if tag not in root_causes)

        out: dict[str, Any] = {
            "key": self.key,
            "started_at": self.started_at,
            **self._result(),
            "total_lives_lost": sum(leak["lives_cost"] for leak in leaks),
            "total_leak_events": len(leaks),
            "leak_events": leaks,
            **_leak_breakdown(leaks),
            "hero_deaths": losses["hero_died"],
            "tower_blocks": losses["tower_blocked"],
            "tower_destructions": losses["tower_destroyed"],
            "resource_waste": {
                "leaks_with_idle_gold_ge_100": sum(leak["idle_gold"] >= IDLE_GOLD for leak in leaks),
                "max_idle_gold_at_leak": max((leak["idle_gold"] for leak in leaks), default=0),
                "leaks_with_unused_abilities": sum(bool(leak.get("ready_air_abilities", leak["ready_abilities"]))
                                                   for leak in leaks),
            },
            "root_causes": root_causes,
            "diagnostics": [{"basis": "observed", **d} for d in sorted(diagnostics, key=lambda d: d["tick"])],
            "observed_enemies": self.observed_enemies,
            "observed_waves": waves,
            "mechanics": self.mechanics,
        }
        if self.formation:
            out["formation"] = self.formation
        if self.initial_loadout is not None:
            out["loadout"] = self.initial_loadout
        if self.dropped_events:
            out["dropped_events"] = self.dropped_events
        return out

    def save(self, filename: str | None = None) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fname = filename or (
            f"{self.game_id}_L{self.level_idx:02d}_m{self.level_mode}_d{self.level_difficulty}_{self.started_at}.json"
        )
        out_path = self.data_dir / fname
        if filename is None:
            # Keep rapid retries separate, but update the same file for a late restart receipt.
            if self._run_path is None:
                index = 1
                while out_path.exists():
                    index += 1
                    out_path = self.data_dir / f"{Path(fname).stem}_{index}.json"
                self._run_path = out_path
            out_path = self._run_path
        payload = {
            "analysis": self.analyze(),
            "actions": self.actions,
            "events": self.events,
            "execute_configs": self.execute_configs,
            "decisions": self.decisions,
        }
        tmp_path = out_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp_path.replace(out_path)
        return out_path
