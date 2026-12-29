"""One optional move at a normal stop. No extra polling, timers or orders."""

from __future__ import annotations

import math
from typing import Any

from tactics.common import pick, tower_slot
from tactics.topology import (
    _build_sampled_paths,
    _ellipse_dist,
    attack_ellipses,
    covering_towers,
    project_enemy_lead_pos,
)


def _distance(p: dict, q: dict) -> float:
    return _ellipse_dist(p["x"], p["y"], q["x"], q["y"])


def _safe_distance(enemy: dict) -> float:
    # Leave room for a squad to spread out. Treat unknown ranged reach conservatively.
    return (enemy.get("ranged_range") or math.inf) + 15 if enemy.get("ranged") else 55


def _can_train(hero: dict, enemies: list[dict]) -> bool:
    return (hero.get("state") == "idle" and (hero.get("progression") or {}).get("can_level_in_stage")
            and (hero.get("hp") or 0) >= 0.85 * hero["hp_max"]
            and ((hero.get("idle_sec") or 0) >= 8 or (hero.get("xp_stalled_sec") or 0) >= 12)
            and not any(e.get("is_boss") or e.get("is_miniboss") for e in enemies))


def _attack_window(point, target, enemies, samples, seconds, reach, minimum) -> bool:
    # Estimate the local fight on arrival. A pack may close the gap during the walk.
    x, y = project_enemy_lead_pos(target, samples, seconds)
    # Skip a fast target that would already have passed the proposed position.
    dx, dy = target["pos"]["x"] - point["x"], target["pos"]["y"] - point["y"]
    if dx * (x - point["x"]) + dy * (y - point["y"]) < 0:
        return False
    gap = _ellipse_dist(point["x"], point["y"], x, y)
    if reach:
        if not max(minimum + 10, reach * 0.55) <= gap <= reach * 0.95:
            return False
    elif gap > 35:
        return False
    nearby = 1
    for other in enemies:
        if other is target:
            continue
        x, y = project_enemy_lead_pos(other, samples, seconds)
        distance = _ellipse_dist(point["x"], point["y"], x, y)
        if distance <= _safe_distance(other):
            return False
        if distance < 160:
            nearby += 1
            if nearby > 3 or other.get("lives_cost", 1) > 1:
                return False
    return True


def _hero_spot(hero, enemies, paths, fire, threat) -> dict | None:
    """Look downstream of the target on actual road nodes."""
    profile = hero.get("combat_profile") or {}
    reach = profile.get("ranged_range") or 0
    minimum = profile.get("ranged_min_range") or 0
    speed = profile.get("move_speed") or 0
    origin = hero["pos"]
    if threat:
        # A healthy archer can trade shots. Don't retreat after every graze.
        if ((hero.get("hp") or 0) >= 0.85 * hero["hp_max"]
                and minimum <= _distance(origin, threat["pos"]) <= reach):
            return None
    elif any(minimum <= _distance(origin, e["pos"]) <= reach for e in enemies):
        return None

    roads = {p["path_index"]: p["waypoints"] for p in paths if p.get("active", True) and p.get("waypoints")}
    samples = _build_sampled_paths(paths) if not threat else {}
    best, shortest = None, 3 * speed
    for e in ([threat] if threat else enemies):
        if not threat and (e.get("ranged") or e.get("stealth") or e.get("lives_cost", 1) > 1
                           or (e.get("flying") and not profile.get("can_hit_air"))
                           or (not reach and not (profile.get("melee_dmg_avg") and e.get("blocked")))):
            continue
        for p in roads.get(e.get("path_index"), [])[1:-1]:
            if p.get("ni", 0) <= (e.get("node_index") or math.inf):
                continue
            travel = math.hypot(p["x"] - origin["x"], p["y"] - origin["y"])
            if not 32 <= travel < shortest:
                continue
            # Only a melee hero joining an existing block may step close to the target.
            joining = not threat and not reach
            if any(_distance(p, other["pos"]) <= _safe_distance(other)
                   for other in enemies if not joining or other is not e):
                continue
            cover = covering_towers(fire, p["x"], p["y"])
            if not cover or (not threat and not _attack_window(p, e, enemies, samples, travel / speed, reach, minimum)):
                continue
            shortest = travel
            best = {"reason": "ranged_pressure" if threat else "idle_xp", "enemy_id": e["id"], "covered_by": cover,
                    "order": {"cmd": "move_hero", "hero_id": hero["id"], **pick(p, "x", "y")}}
    return best


def position_hint(state: dict[str, Any], topology: dict[str, Any], actions: list[dict] | None = None) -> dict | None:
    """Prioritize safety over XP. Reuse run receipts to avoid suggesting repeated moves."""
    enemies = state.get("enemies") or []
    battle = state.get("battle") or {}
    stops = set(state.get("other_pause_reasons") or [])
    stops.add((state.get("last_auto_pause") or {}).get("reason"))
    if (not enemies or not state.get("paused") or not state.get("in_battle") or state.get("active_slot_idx") != 3
            or state.get("gui_hidden") or state.get("notification_open") or state.get("pause_menu_open")
            or battle.get("game_outcome") is not None or stops.intersection(("leak_danger", "life_lost"))
            or any(e.get("id") is None or not e.get("pos") or (e.get("nodes_to_goal") or 0) <= 20 for e in enemies)):
        return None

    now = battle.get("tick_ts") or 0
    for action in reversed(actions or []):
        if action.get("tick_ts") is None:
            continue
        if now - action["tick_ts"] >= 12:
            break
        if action.get("cmd") in ("move_hero", "set_rally_point"):
            return None

    heroes = [h for h in state.get("heroes") or [] if h.get("id") is not None and h.get("pos") and h.get("hp_max")
              and not h.get("dead") and not h.get("is_clone") and h.get("state") != "moving"]
    towers = state.get("towers") or []
    pressure = any(row.get("ranged_threat_id") for row in heroes + towers)
    paths = state.get("paths") or []
    if not pressure:
        for hero in heroes:
            if _can_train(hero, enemies):
                return _hero_spot(hero, enemies, paths, attack_ellipses(towers), None)
        return None

    threats = {e["id"]: e for e in enemies if e.get("ranged_range")}
    for hero in heroes:
        if threat := threats.get(hero.get("ranged_threat_id")):
            if hint := _hero_spot(hero, enemies, paths, attack_ellipses(towers), threat):
                return hint
    for t in towers:
        threat = threats.get(t.get("ranged_threat_id"))
        rally = t.get("rally_pos")
        if (not threat or not rally or not t.get("can_rally") or t.get("blocked") or t.get("constructing")
                or not (t.get("soldiers") or {}).get("alive")):
            continue
        slot = tower_slot(t)
        tm = (topology.get("towers") or {}).get(str(slot)) or {}
        for p in tm.get("rally_candidates") or []:
            if (p.get("exit_fallback") and p.get("covered_by")
                    and all(_distance(p, e["pos"]) > _safe_distance(e) for e in enemies)
                    and _distance(p, threat["pos"]) >= _distance(rally, threat["pos"]) + 32):
                return {"reason": "ranged_pressure", "enemy_id": threat["id"], "covered_by": p["covered_by"],
                        "order": {"cmd": "set_rally_point", "holder_id": slot, **pick(p, "x", "y")}}
    return None
