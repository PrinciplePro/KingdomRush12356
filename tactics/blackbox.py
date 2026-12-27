"""Per-run blackbox recorder and deterministic post-battle failure/leak attribution.

All outputs are written to a configurable `data_dir` (default: `<repo>/runs/`, gitignored)
and NEVER touch Kingdom Rush save files.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tactics.notes import build_loadout_fingerprint

DEFAULT_RUNS_DIR = Path(__file__).resolve().parent.parent / "runs"


def _pick(source: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: source[k] for k in keys if source.get(k) is not None}


def _hero_snapshot(hero: dict[str, Any]) -> dict[str, Any]:
    out = _pick(hero, "id", "template_name", "level", "xp", "xp_pct", "hp", "hp_max", "state", "pos", "is_clone")
    active = [
        _pick(s, "name", "ready", "cooldown_remaining") for s in hero.get("skills") or []
        if s.get("kind") == "active" and ("ready" in s or "cooldown_remaining" in s)
    ]
    if active:
        out["skills"] = active
    return out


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

            # Lock initial loadout fingerprint on first frame (or first frame a delayed hero spawns).
            # Never overwrite after heroes are locked so mid-battle level-ups do not skew the fingerprint.
            if self.initial_loadout is None:
                self.initial_loadout = build_loadout_fingerprint(state)
            elif not self.initial_loadout.get("heroes"):
                has_real_hero = any(
                    isinstance(h, dict) and not h.get("is_clone") for h in (state.get("heroes") or [])
                )
                if has_real_hero:
                    self.initial_loadout = build_loadout_fingerprint(state)

        if isinstance(state.get("towers"), list):
            built: list[dict[str, Any]] = []
            for t in state["towers"]:
                if not isinstance(t, dict) or t.get("is_holder"):
                    continue
                hk = t.get("holder_id") if t.get("holder_id") is not None else t.get("id")
                built.append(
                    {
                        "slot": f"T{hk}",
                        "template": t.get("template_name"),
                        "level": t.get("level"),
                    }
                )
            self._last_built_towers = built

        self.record_enemies(state)

    def record_enemies(self, state: dict[str, Any]) -> None:
        """Only actual on-board sightings, including intermediate execute polls."""
        cur_wave = int((state.get("battle") or {}).get("wave_group_number") or 0)
        for e in state.get("enemies") or []:
            tname = e.get("template_name")
            if not isinstance(tname, str) or not tname:
                continue
            prev = self.observed_enemies.get(tname)
            lives = int(e["lives_cost"]) if e.get("lives_cost") is not None else 1
            if prev is None:
                self.observed_enemies[tname] = {
                    "hp_max": e.get("hp_max"),
                    "armor": float(e.get("armor") or 0.0),
                    "magic_armor": float(e.get("magic_armor") or 0.0),
                    "flying": bool(e.get("flying")),
                    "lives_cost": lives,
                    "first_seen_wave": cur_wave,
                }
            else:
                if e.get("hp_max") and (prev.get("hp_max") is None or e["hp_max"] > prev["hp_max"]):
                    prev["hp_max"] = e["hp_max"]
                prev["armor"] = max(prev["armor"], float(e.get("armor") or 0.0))
                prev["magic_armor"] = max(prev["magic_armor"], float(e.get("magic_armor") or 0.0))
                prev["flying"] = prev["flying"] or bool(e.get("flying"))
                prev["lives_cost"] = max(prev["lives_cost"], lives)

            seen = self.observed_enemies[tname]
            if e.get("immune_to"):
                seen["immune_to"] = sorted(set(seen.get("immune_to", [])) | set(e["immune_to"]))
            for key in ("dodge", "death_spawn_count", "death_explosion"):
                if key in e:
                    seen[key] = e[key]

            if cur_wave > 0:
                eid = e.get("id")
                is_new_enemy = (eid is None) or (eid not in self._seen_enemy_ids)
                if is_new_enemy:
                    if eid is not None:
                        self._seen_enemy_ids.add(eid)
                    wk = str(cur_wave)
                    wrec = self.observed_waves.setdefault(wk, {"paths": [], "enemies": {}})
                    pi = e.get("path_index")
                    if pi is not None:
                        pi_int = int(pi)
                        if pi_int not in wrec["paths"]:
                            wrec["paths"].append(pi_int)
                            wrec["paths"].sort()
                    if eid is not None:
                        wrec["enemies"][tname] = wrec["enemies"].get(tname, 0) + 1
                    else:
                        wrec["enemies"][tname] = max(wrec["enemies"].get(tname, 0), 1)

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
    ) -> None:
        self.actions.append(
            {
                "cmd": cmd,
                "params": params or {},
                "ok": bool(ok),
                "wave": wave if wave is not None else self.last_battle_meta.get("wave_group_number", 0),
                "tick": tick if tick is not None else self.last_battle_meta.get("tick", 0),
                "error_code": error_code,
                **_pick(receipt or {}, "tick", "tick_ts", "wave", "gold_before", "gold_after", "event_seq"),
                **_pick(result or {}, "settled", "settlement", "expected_cost", "cost", "pulse_ticks"),
            }
        )

    def record_execute(self, config: dict[str, Any], reason: str, state: dict[str, Any] | None) -> None:
        """One stop per advance. Keep only scalar evidence and zero-based references."""
        if config not in self.execute_configs:
            self.execute_configs.append(config)
        config_index = self.execute_configs.index(config)
        if state is None:
            self.decisions.append({"config": config_index, "stop_reason": reason, "snapshot_unavailable": True})
            return
        battle = state.get("battle") or {}
        tick = battle.get("tick")
        lap = state.get("last_auto_pause") or {}
        auto = lap.get("reason") and lap.get("tick", tick) == tick
        decision = {
            "config": config_index,
            "pause_reason": lap["reason"] if auto else reason,
            "wave": battle.get("wave_group_number"),
            **_pick(battle, "tick", "tick_ts", "lives", "gold"),
            **_pick(state, "event_seq"),
            "heroes": [_hero_snapshot(h) for h in state.get("heroes") or []],
            "abilities": [
                _pick(a, "id", "ready" if "ready" in a else "usable", "cooldown_remaining", "unusable_reason")
                for a in state.get("abilities") or []
            ],
        }
        if reason != decision["pause_reason"]:
            decision["stop_reason"] = reason
        if auto and lap.get("detail"):
            decision["detail"] = lap["detail"]
        if auto and state.get("other_pause_reasons"):
            decision["other_pause_reasons"] = state["other_pause_reasons"]
        enemies = (e for e in state.get("enemies") or [] if e.get("nodes_to_goal") is not None)
        threats = sorted(enemies, key=lambda e: e["nodes_to_goal"])[:3]
        if threats:
            decision["threats"] = [
                _pick(e, "id", "template_name", "path_index", "nodes_to_goal", "hp", "blocked", "stunned", "pos")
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
            if row.get("snapshot_unavailable"):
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

    def analyze(self) -> dict[str, Any]:
        """Produce deterministic, hard-fact post-battle attribution."""
        leaks: list[dict[str, Any]] = []
        hero_deaths: list[dict[str, Any]] = []
        tower_blocks: list[dict[str, Any]] = []
        tower_destructions: list[dict[str, Any]] = []
        leaks_by_wave: dict[str, int] = {}
        leaks_by_path: dict[str, int] = {}
        leaks_by_enemy: dict[str, dict[str, Any]] = {}

        total_lives_lost = 0
        leaks_with_idle_gold = 0
        max_idle_gold_at_leak = 0
        leaks_with_unused_abilities = 0
        root_causes: list[str] = []

        def add_cause(tag: str) -> None:
            if tag not in root_causes:
                root_causes.append(tag)

        for ev_idx, ev in enumerate(self.events):
            etype = ev.get("type")
            d = ev.get("data") or {}
            wave = int(ev.get("wave") or 0)
            if etype == "enemy_leaked":
                lives_cost = int(d.get("lives_cost") or 1)
                total_lives_lost += lives_cost
                tname = str(d.get("template_name") or "unknown")
                pi = d.get("path_index")
                armor = float(d.get("armor") or 0.0)
                magic_armor = float(d.get("magic_armor") or 0.0)
                flying = bool(d.get("flying"))
                idle_gold = int(d.get("idle_gold") or 0)
                ready_abilities = list(d.get("ready_abilities") or [])

                leak_entry: dict[str, Any] = {
                    **_pick(ev, "seq", "tick_ts"),
                    **_pick(d, "enemy_id"),
                    "before_loss": self._before_loss(ev),
                    "wave": wave,
                    "tick": ev.get("tick", 0),
                    "path_index": pi,
                    "template_name": tname,
                    "lives_cost": lives_cost,
                    "armor": armor,
                    "magic_armor": magic_armor,
                    "flying": flying,
                    "idle_gold": idle_gold,
                    "ready_abilities": ready_abilities,
                }
                if ev_idx in self._leak_tower_snapshots:
                    leak_entry["towers_at_leak"] = [dict(t) for t in self._leak_tower_snapshots[ev_idx]]
                elif isinstance(d.get("towers_at_leak"), list):
                    leak_entry["towers_at_leak"] = list(d["towers_at_leak"])
                leaks.append(leak_entry)

                wk = str(wave)
                leaks_by_wave[wk] = leaks_by_wave.get(wk, 0) + lives_cost
                pk = str(pi) if pi is not None else "unknown"
                leaks_by_path[pk] = leaks_by_path.get(pk, 0) + lives_cost

                eb = leaks_by_enemy.setdefault(
                    tname,
                    {
                        "count": 0,
                        "lives_lost": 0,
                        "armor": armor,
                        "magic_armor": magic_armor,
                        "flying": flying,
                        "waves": [],
                    },
                )
                eb["count"] += 1
                eb["lives_lost"] += lives_cost
                if wave not in eb["waves"]:
                    eb["waves"].append(wave)

                if idle_gold >= 100:
                    leaks_with_idle_gold += 1
                if idle_gold > max_idle_gold_at_leak:
                    max_idle_gold_at_leak = idle_gold
                if ready_abilities:
                    leaks_with_unused_abilities += 1

                if lives_cost >= 5:
                    add_cause("BOSS_MULTI_LIFE_LEAK")
                if flying:
                    add_cause("FLYING_LEAK")
                if armor >= 0.4:
                    add_cause("HIGH_ARMOR_LEAK")
                if magic_armor >= 0.4:
                    add_cause("HIGH_MAGIC_ARMOR_LEAK")
                if idle_gold >= 100:
                    add_cause("IDLE_GOLD_AT_LEAK")
                if ready_abilities:
                    add_cause("UNUSED_ABILITIES_AT_LEAK")

            elif etype == "hero_died":
                hero_deaths.append(
                    {
                        "wave": wave,
                        "tick": ev.get("tick", 0),
                        "hero_id": d.get("hero_id"),
                        "template_name": d.get("template_name"),
                    }
                )
                add_cause("HERO_DIED_DURING_BATTLE")

            elif etype == "tower_blocked":
                tower_blocks.append(
                    {
                        "wave": wave,
                        "tick": ev.get("tick", 0),
                        "tower_id": d.get("tower_id"),
                        "holder_id": d.get("holder_id"),
                        "template_name": d.get("template_name"),
                        "block_info": d.get("block_info"),
                    }
                )
                add_cause("TOWER_BLOCKED_DURING_BATTLE")

            elif etype == "tower_destroyed":
                tower_destructions.append(
                    {
                        "wave": wave,
                        "tick": ev.get("tick", 0),
                        "tower_id": d.get("tower_id"),
                        "holder_id": d.get("holder_id"),
                        "template_name": d.get("template_name"),
                        "spent": int(d.get("spent") or 0),
                    }
                )
                add_cause("TOWER_DESTROYED_BY_BOSS")

        outcome_str = "in_progress"
        stars = 0
        lives_left = self.last_battle_meta.get("lives", 0)
        if isinstance(self.outcome, dict):
            if self.outcome.get("victory") is True:
                outcome_str = "victory"
                stars = int(self.outcome.get("stars") or 0)
                lives_left = int(self.outcome.get("lives_left") or lives_left)
            elif self.outcome.get("victory") is False or self.outcome.get("raw") == "defeat":
                outcome_str = "defeat"
                stars = 0
                lives_left = 0

        out: dict[str, Any] = {
            "key": {
                "game_id": self.game_id,
                "level_idx": self.level_idx,
                "level_mode": self.level_mode,
                "level_difficulty": self.level_difficulty,
            },
            "started_at": self.started_at,
            "outcome": outcome_str,
            "stars": stars,
            "lives_left": lives_left,
            "total_lives_lost": total_lives_lost,
            "total_leak_events": len(leaks),
            "leak_events": leaks,
            "leaks_by_wave": leaks_by_wave,
            "leaks_by_path": leaks_by_path,
            "leaks_by_enemy": leaks_by_enemy,
            "hero_deaths": hero_deaths,
            "tower_blocks": tower_blocks,
            "tower_destructions": tower_destructions,
            "resource_waste": {
                "leaks_with_idle_gold_ge_100": leaks_with_idle_gold,
                "max_idle_gold_at_leak": max_idle_gold_at_leak,
                "leaks_with_unused_abilities": leaks_with_unused_abilities,
            },
            "root_causes": root_causes,
            "observed_enemies": self.observed_enemies,
            "observed_waves": self.observed_waves,
        }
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
