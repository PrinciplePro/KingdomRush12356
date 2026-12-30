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
    # Native death auras and damaging death bullets both use the attack ellipse.
    blast = (enemy.get("death_explosion") or {}).get("radius") or 0
    ranged = (enemy.get("ranged_range") or math.inf) if enemy.get("ranged") else 0
    return max(55, blast + 15, ranged + 15)


def rally_points(towers: list[dict]) -> dict[str, dict]:
    return {f"T{tower_slot(t)}": t["rally_pos"] for t in towers
            if t.get("can_rally") and t.get("rally_pos") and tower_slot(t) is not None
            and not (t.get("is_holder") or t.get("blocked") or t.get("constructing"))}


def in_basic_range(profile: dict, origin: dict, point: dict) -> bool:
    return (profile.get("ranged_min_range") or 0) <= _distance(origin, point) <= (profile.get("ranged_range") or 0)


def _travel_seconds(profile: dict, travel: float) -> float | None:
    threshold = profile.get("teleport_min_distance")
    if profile.get("can_teleport") and threshold is not None and travel > threshold:
        anim, delay = profile.get("teleport_anim_sec"), profile.get("teleport_delay")
        if anim and anim > 0 and delay is not None and delay >= 0:
            return anim + delay
        return None  # No reliable arrival estimate.
    speed = profile.get("move_speed") or 0
    return travel / speed if travel < 3 * speed else None


def _can_train(hero: dict, enemies: list[dict]) -> bool:
    return (hero.get("state") == "idle" and not hero.get("recent_support")
            and (hero.get("progression") or {}).get("can_level_in_stage")
            and (hero.get("hp") or 0) >= 0.85 * hero["hp_max"]
            and ((hero.get("idle_sec") or 0) >= 8 or (hero.get("xp_stalled_sec") or 0) >= 12
                 or (hero.get("no_contact_sec") or 0) >= 8)
            and not any(e.get("is_boss") or e.get("is_miniboss") for e in enemies))


def _attack_window(point, target, enemies, samples, seconds, reach, minimum) -> bool:
    # Estimate the local fight on arrival. A pack may close the gap during the walk.
    x, y = project_enemy_lead_pos(target, samples, seconds)
    # Skip a fast target that would already have passed the proposed position.
    dx, dy = target["pos"]["x"] - point["x"], target["pos"]["y"] - point["y"]
    if dx * (x - point["x"]) + dy * (y - point["y"]) < 0:
        return False
    gap = _ellipse_dist(point["x"], point["y"], x, y)
    if target.get("death_explosion") and gap <= _safe_distance(target):
        return False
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


def _hero_spot(hero, enemies, paths, towers, threat) -> dict | None:
    """Score only points validated for this hero on the current paused frame."""
    candidates = hero.get("move_candidates")
    if not candidates:
        return None
    profile = hero.get("combat_profile") or {}
    reach = profile.get("ranged_range") or 0
    minimum = profile.get("ranged_min_range") or 0
    origin = hero["pos"]
    if threat:
        # A healthy archer can trade shots. Don't retreat after every graze.
        if ((hero.get("hp") or 0) >= 0.85 * hero["hp_max"]
                and minimum <= _distance(origin, threat["pos"]) <= reach):
            return None
    elif reach and any(in_basic_range(profile, origin, e["pos"]) and not e.get("stealth")
                       and (not e.get("flying") or profile.get("can_hit_air")) for e in enemies):
        return None

    joining = not threat and not reach
    if threat:
        targets = [threat]
    else:
        targets = [e for e in enemies if not e.get("ranged") and not e.get("stealth")
                   and e.get("lives_cost", 1) <= 1 and (not e.get("flying") or profile.get("can_hit_air"))
                   and (reach or (profile.get("melee_dmg_avg") and e.get("blocked") and not e.get("death_explosion")))]
    if not targets:
        return None

    fire = attack_ellipses(towers)
    samples = _build_sampled_paths(paths)
    rallies = rally_points(towers) if reach and not threat else {}
    blocks = [e["pos"] for e in enemies if e.get("blocked")] if reach and not threat else []
    best = best_score = None
    for p in candidates:
        travel = math.hypot(p["x"] - origin["x"], p["y"] - origin["y"])
        seconds = _travel_seconds(profile, travel)
        if travel < 32 or seconds is None:
            continue
        cover = covering_towers(fire, p["x"], p["y"])
        if not cover:
            continue
        score = (sum(in_basic_range(profile, p, q) for q in rallies.values()),
                 sum(in_basic_range(profile, p, q) for q in blocks), -seconds, -travel)
        if best_score is not None and score <= best_score:
            continue
        # Only a melee hero joining an existing block may step close to its target.
        close = [other for other in enemies if _distance(p, other["pos"]) <= _safe_distance(other)]
        if close and (not joining or len(close) > 1):
            continue
        if threat and any(other.get("death_explosion") and
                          _ellipse_dist(p["x"], p["y"], *project_enemy_lead_pos(other, samples, seconds))
                          <= _safe_distance(other) for other in enemies):
            continue
        for e in targets:
            if close and close[0] is not e:
                continue
            if "path_index" in p and (p["path_index"] != e.get("path_index")
                                      or p.get("ni", 0) <= (e.get("node_index") or math.inf)):
                continue
            if not threat and not _attack_window(p, e, enemies, samples, seconds, reach, minimum):
                continue
            best_score = score
            best = {"reason": "ranged_pressure" if threat else "idle_xp", "enemy_id": e["id"], "covered_by": cover,
                    "order": {"cmd": "move_hero", "hero_id": hero["id"], **pick(p, "x", "y")}}
            break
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
                if hint := _hero_spot(hero, enemies, paths, towers, None):
                    return hint
        return None

    threats = {e["id"]: e for e in enemies if e.get("ranged_range")}
    for hero in heroes:
        if threat := threats.get(hero.get("ranged_threat_id")):
            if hint := _hero_spot(hero, enemies, paths, towers, threat):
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
