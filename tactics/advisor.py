"""Low-token, cross-gen tactical state summarizer fusing live state, path topology, and stage notes."""

from __future__ import annotations

import math
from typing import Any

from tactics.common import HEAVY_ARMOR, pick, top_threats, tower_slot
from tactics.notes import build_loadout_fingerprint, note_for_loadout
from tactics.positioning import in_basic_range, position_hint, rally_points
from tactics.topology import analyze_tower_topology, compute_enemy_clusters

_MODE_NAMES: dict[int, str] = {
    1: "campaign",
    2: "heroic",
    3: "iron",
    4: "endless",
}

_DEFAULT_LIVES_MAX: dict[str, int] = {
    "campaign": 20,
    "heroic": 1,
    "iron": 1,
    "endless": 10,
}


def resolve_mode_name(battle: dict[str, Any]) -> str | int | None:
    """Resolve readable game mode name ('campaign'/'heroic'/'iron'/'endless') from raw battle dict."""
    mn = battle.get("mode_name")
    if isinstance(mn, str) and mn and mn != "unknown":
        return mn
    lm = battle.get("level_mode")
    if isinstance(lm, int) and lm in _MODE_NAMES:
        return _MODE_NAMES[lm]
    if isinstance(mn, str) and mn:
        return mn
    return lm


def _clean_desc(text: Any, max_chars: int = 110) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").replace("\t", " ").split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip() + "..."
    return cleaned


def _resolve_hero_near_tower(
    hero: dict[str, Any],
    towers: list[dict[str, Any]],
    paths: list[dict[str, Any]],
) -> str | None:
    pos = hero.get("pos")
    if not isinstance(pos, dict) or pos.get("x") is None or pos.get("y") is None:
        return None
    hx, hy = float(pos["x"]), float(pos["y"])

    exit_dist: float | None = None
    for p in paths:
        if not p.get("active", True):
            continue
        ep = p.get("exit_pos")
        if not isinstance(ep, dict):
            wps = p.get("waypoints") or []
            ep = wps[-1] if wps else None
        if isinstance(ep, dict) and ep.get("x") is not None and ep.get("y") is not None:
            d = math.hypot(hx - float(ep["x"]), hy - float(ep["y"]))
            if exit_dist is None or d < exit_dist:
                exit_dist = d

    nearest_slot: str | None = None
    tower_dist: float | None = None
    for t in towers:
        hk = tower_slot(t)
        if hk is None:
            continue
        cand_dists: list[float] = []
        tp = t.get("pos")
        if isinstance(tp, dict) and tp.get("x") is not None and tp.get("y") is not None:
            cand_dists.append(math.hypot(hx - float(tp["x"]), hy - float(tp["y"])))
        if not t.get("is_holder") and t.get("can_rally"):
            rp = t.get("rally_pos")
            if isinstance(rp, dict) and rp.get("x") is not None and rp.get("y") is not None:
                cand_dists.append(math.hypot(hx - float(rp["x"]), hy - float(rp["y"])))
        if not cand_dists:
            continue
        d = min(cand_dists)
        if tower_dist is None or d < tower_dist:
            tower_dist = d
            nearest_slot = f"T{hk}"

    if exit_dist is not None and exit_dist <= 110.0 and (tower_dist is None or exit_dist <= tower_dist):
        return "exit"
    if nearest_slot is not None and tower_dist is not None and tower_dist <= 160.0:
        return nearest_slot
    if exit_dist is not None and exit_dist <= 180.0:
        return "exit"
    return nearest_slot or ("exit" if exit_dist is not None else None)


def _find_nearest_slot_to_point(x: float, y: float, towers: list[dict[str, Any]]) -> str | None:
    best_slot: str | None = None
    best_d = float("inf")
    for t in towers:
        hk = tower_slot(t)
        tp = t.get("pos")
        if hk is None or not isinstance(tp, dict) or tp.get("x") is None or tp.get("y") is None:
            continue
        d = math.hypot(x - float(tp["x"]), y - float(tp["y"]))
        if d < best_d:
            best_d = d
            best_slot = f"T{hk}"
    return best_slot


def _tower_family(fam: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {"family": str(fam["family"]), "allowed": bool(fam.get("allowed"))}
    if fam.get("max_tier") is not None:
        entry["max_tier"] = int(fam["max_tier"])
    for key in ("allowed_specializations", "locked_specializations"):
        if fam.get(key):
            entry[key] = list(fam[key])
    return entry


def _loadout_rules(state: dict[str, Any], battle: dict[str, Any]) -> dict[str, Any]:
    mode_name = resolve_mode_name(battle)
    lives_max = battle.get("lives_max")
    if lives_max is None and isinstance(mode_name, str):
        lives_max = _DEFAULT_LIVES_MAX.get(mode_name)
    rules: dict[str, Any] = {
        "game": state.get("game"),
        "level_idx": battle.get("level_idx"),
        "wave_group_number": battle.get("wave_group_number"),
        "mode": battle.get("level_mode"),
        "mode_name": mode_name,
        "difficulty": battle.get("level_difficulty"),
        "lives": battle.get("lives"),
        "lives_max": lives_max,
        "max_upgrade_level": battle.get("max_upgrade_level"),
        "hero_enabled": True if battle.get("hero_enabled") is None else bool(battle.get("hero_enabled")),
        "locked_towers": list(battle.get("locked_towers") or []),
    }
    raw_families = battle.get("tower_families")
    if isinstance(raw_families, list):
        families = [_tower_family(fam) for fam in raw_families if isinstance(fam, dict) and fam.get("family")]
        if families:
            rules["allowed_tower_families"] = [fam["family"] for fam in families if fam["allowed"]]
            rules["disabled_tower_families"] = [fam["family"] for fam in families if not fam["allowed"]]
            rules["tower_families"] = families
    return rules


def _loadout_upgrades(battle: dict[str, Any]) -> dict[str, Any]:
    raw_upg = battle.get("upgrades")
    if not isinstance(raw_upg, dict):
        return {"cap": battle.get("max_upgrade_level"), "effective": {}, "raw": {}, "capped": []}
    raw_map = dict(raw_upg["raw"]) if isinstance(raw_upg.get("raw"), dict) else {}
    eff_map = dict(raw_upg["effective"]) if isinstance(raw_upg.get("effective"), dict) else {}
    capped = [str(k) for k in (raw_upg.get("capped") or [])]
    report: dict[str, Any] = {"cap": raw_upg.get("cap"), "effective": eff_map, "raw": raw_map, "capped": capped}
    details = [
        {"key": k, "raw": raw_map[k], "effective": eff_map[k]} for k in capped if k in raw_map and k in eff_map
    ]
    if details:
        report["capped_details"] = details
    return report


def _hero_progression(h: dict[str, Any], game_id: str) -> dict[str, Any]:
    raw = h.get("progression") if isinstance(h.get("progression"), dict) else {}
    raw_lv = h.get("lv") if h.get("lv") is not None else h.get("level")
    lv = int(raw.get("lv") if raw.get("lv") is not None else (raw_lv if raw_lv is not None else 1))
    max_lv = int(raw.get("max_lv") if raw.get("max_lv") is not None else 10)
    can_level = (
        bool(raw["can_level_in_stage"])
        if "can_level_in_stage" in raw
        else ((not h.get("is_clone")) and lv < max_lv)
    )
    progression: dict[str, Any] = {
        "mode": str(raw.get("mode") or ("stage_reset" if game_id == "kr1" else "persistent")),
        "lv": lv,
        "max_lv": max_lv,
        "can_level_in_stage": can_level,
    }
    xp_pct = raw.get("xp_pct") if raw.get("xp_pct") is not None else h.get("xp_pct")
    if can_level and xp_pct is not None:
        progression["xp_pct"] = int(xp_pct)
    return progression


def _hero_combat_profile(h: dict[str, Any]) -> dict[str, Any]:
    raw = h.get("combat_profile") if isinstance(h.get("combat_profile"), dict) else {}
    profile = pick(raw, "hp_max") or pick(h, "hp_max")
    profile.update(pick(raw, "armor", "magic_armor", "respawn_sec", "melee_dmg_avg", "ranged_dmg_avg", "ranged_range"))
    if "can_hit_air" in raw:
        profile["can_hit_air"] = bool(raw["can_hit_air"])
    profile.update(pick(raw, "ranged_min_range", "move_speed"))
    if raw.get("can_teleport"):
        profile.update(pick(raw, "teleport_min_distance", "teleport_delay", "teleport_anim_sec"))
    for flag in ("is_flying", "can_teleport"):
        if raw.get(flag):
            profile[flag] = True
    return profile


def _skill_level(sk: dict[str, Any]) -> int:
    return int(sk.get("level") if sk.get("level") is not None else (sk.get("lv") or 0))


def _skill_card(sk: dict[str, Any], prog_mode: str) -> dict[str, Any]:
    sk_id = sk.get("name") or sk.get("id")
    raw_kind = sk.get("kind") or "passive"
    lvl = _skill_level(sk)
    is_kr3_ult = (raw_kind == "ultimate" and sk.get("controller_name") is not None)

    # Refinement #3: KR2/KR3 persistent unlearned skills (lv==0, non-ultimate) emit ONLY id & lv:0.
    if prog_mode == "persistent" and lvl <= 0 and not is_kr3_ult:
        return {"id": sk_id, "lv": 0}

    kind = {"ultimate": "active", "active": "auto_cast"}.get(raw_kind, raw_kind)
    card: dict[str, Any] = {
        "id": sk_id,
        "lv": lvl,
        "max_lv": int(sk.get("max_level") if sk.get("max_level") is not None else max(3, lvl)),
        "kind": kind,
    }
    if lvl <= 0 and sk.get("unlock_lv") is not None:
        card["unlock_lv"] = int(sk["unlock_lv"])
    card.update(pick(sk, "controller_name"))
    if kind != "passive":
        castable = lvl > 0 or is_kr3_ult
        if castable:
            card["ready"] = bool(sk.get("ready"))
        if sk.get("cooldown_total") is not None:
            card["cd_total"] = sk["cooldown_total"]
        if castable and sk.get("cooldown_remaining") is not None:
            card["cd_sec"] = sk["cooldown_remaining"]
    if isinstance(sk.get("params"), dict) and sk["params"]:
        card["params"] = sk["params"]
    desc = _clean_desc(sk.get("desc"), max_chars=110)
    if desc is not None:
        card["desc"] = desc
    return card


def _hero_card(h: dict[str, Any], game_id: str) -> dict[str, Any]:
    progression = _hero_progression(h, game_id)
    card: dict[str, Any] = {
        "id": h.get("id"),
        "template": h.get("template_name"),
        "hp": h.get("hp"),
        "hp_max": h.get("hp_max"),
        "dead": bool(h.get("dead")),
        "combat_profile": _hero_combat_profile(h),
        "progression": progression,
    }
    for key in ("name", "special_summary"):
        if h.get(key):
            card[key] = h[key]
    card.update(_hero_timers(h))
    card["skills"] = [_skill_card(sk, progression["mode"]) for sk in h.get("skills") or [] if isinstance(sk, dict)]
    return card


def _hero_timers(h: dict[str, Any]) -> dict[str, Any]:
    """Clone lifetime and revive countdown, shared by the opening card and the live digest."""
    out: dict[str, Any] = {}
    if h.get("is_clone"):
        out["is_clone"] = True
        out.update(pick(h, "remaining_sec"))
    if h.get("dead") and h.get("revive_remaining_sec") is not None:
        out["revive_sec"] = h["revive_remaining_sec"]
    return out


def _ability_card(a: dict[str, Any], upgrades: dict[str, Any]) -> dict[str, Any]:
    effective, raw = upgrades["effective"], upgrades["raw"]
    card: dict[str, Any] = {
        "slot": a.get("slot"),
        "id": a.get("id"),
        "kind": a.get("kind"),
        "target_mode": a.get("target_mode"),
        "usable": bool(a.get("usable")),
        "reason": a.get("unusable_reason"),
        "cd_total": a.get("cooldown_total"),
        "cd_sec": a.get("cooldown_remaining"),
        **pick(a, "controller_name", "can_hit_air"),
    }
    uclass = a.get("upgrade_class")
    if uclass is None:
        candidates = {"power_1": ("thunder", "rain"), "power_2": ("reinforcements",)}.get(a.get("id"), ())
        uclass = next((name for name in candidates if name in effective), None)
    if uclass is not None:
        card["upgrade_class"] = uclass
        eff_lv = a.get("upgrade_level") if a.get("upgrade_level") is not None else effective.get(uclass)
        raw_lv = a.get("upgrade_raw_level") if a.get("upgrade_raw_level") is not None else raw.get(uclass)
        if eff_lv is not None:
            card["upgrade_level"] = eff_lv
        if raw_lv is not None:
            card["upgrade_raw_level"] = raw_lv
    return card


def build_loadout_report(state: dict[str, Any]) -> dict[str, Any]:
    """Build cold static opening dossier for `inspect(target='loadout')` (rules, upgrades, self-describing hero cards, abilities)."""
    battle = state.get("battle") or {}
    game_id = str(state.get("game") or "").lower()
    upgrades = _loadout_upgrades(battle)
    return {
        "rules": _loadout_rules(state, battle),
        "upgrades": upgrades,
        "heroes": [_hero_card(h, game_id) for h in state.get("heroes") or [] if isinstance(h, dict)],
        "abilities": [_ability_card(a, upgrades) for a in state.get("abilities") or [] if isinstance(a, dict)],
    }


def _lane_pressure(paths: list[dict[str, Any]], enemies: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    def empty_lane() -> dict[str, Any]:
        return {
            "enemy_count": 0,
            "total_hp": 0.0,
            "closest_nodes_to_goal": None,
            "flying_count": 0,
            "armored_count": 0,
            "magic_res_count": 0,
        }

    lanes = {str(p["path_index"]): empty_lane() for p in paths if p.get("active", True)}
    for e in enemies:
        pk = str(e.get("path_index") if e.get("path_index") is not None else "unknown")
        lp = lanes.setdefault(pk, empty_lane())
        lp["enemy_count"] += 1
        lp["total_hp"] = round(lp["total_hp"] + float(e.get("hp") or 0.0), 1)
        ntg = e.get("nodes_to_goal")
        if ntg is not None and (lp["closest_nodes_to_goal"] is None or ntg < lp["closest_nodes_to_goal"]):
            lp["closest_nodes_to_goal"] = ntg
        if e.get("flying"):
            lp["flying_count"] += 1
        if float(e.get("armor") or 0.0) >= HEAVY_ARMOR:
            lp["armored_count"] += 1
        if float(e.get("magic_armor") or 0.0) >= HEAVY_ARMOR:
            lp["magic_res_count"] += 1
    return lanes


def _threat_digest(e: dict[str, Any]) -> dict[str, Any]:
    threat: dict[str, Any] = {
        "id": e.get("id"),
        "template": e.get("template_name"),
        "hp": e.get("hp"),
        "hp_max": e.get("hp_max"),
        "armor": e.get("armor", 0),
        "magic_armor": e.get("magic_armor", 0),
        "flying": bool(e.get("flying")),
        "lives_cost": e.get("lives_cost", 1),
        "path": e.get("path_index"),
        "nodes_to_goal": e.get("nodes_to_goal"),
        "pos": e.get("pos"),
        **pick(e, "effective_speed", "eta_sec", "aa_window_sec"),
    }
    if e.get("dodge"):
        threat["dodge"] = pick(e["dodge"], "scope", "chance")
    for flag in ("blocked", "stunned"):
        if e.get(flag):
            threat[flag] = True
    sf = e.get("slow_factor")
    if sf is not None and float(sf) < 0.999:
        threat["slow_factor"] = sf
    for flag in ("is_boss", "is_miniboss", "ranged", "stealth", "ranged_untargetable"):
        if e.get(flag):
            threat[flag] = True
    if e.get("immune_to"):
        threat["immune_to"] = e["immune_to"]
    return threat


def _special_action(so: dict[str, Any]) -> dict[str, Any]:
    sa: dict[str, Any] = {
        "action": so.get("action"),
        "ready": bool(so.get("ready")),
        **pick(so, "soldier", "attack_index", "price", "can_hit_air"),
    }
    for flag in ("affordable", "needs_point"):
        if so.get(flag) is not None:
            sa[flag] = bool(so[flag])
    if so.get("soldiers_max"):
        sa["soldiers"] = f"{so.get('soldiers_current', 0)}/{so['soldiers_max']}"
    if so.get("cooldown_remaining") is not None:
        sa["cd_sec"] = so["cooldown_remaining"]
    sa.update(pick(so, "reason"))
    return sa


def _next_upgrades(t: dict[str, Any], gold: float) -> list[dict[str, Any]]:
    """What is still too expensive, and by how much."""
    out: list[dict[str, Any]] = []
    for key, options in (("template", t.get("upgrade_options")), ("power", t.get("power_options"))):
        for o in options or []:
            if o.get("affordable") or o.get("price") is None or (key == "power" and o.get("maxed")):
                continue
            price = int(o["price"])
            out.append({key: o[key], "price": price, "need": max(0, int(round(price - gold))), **pick(o, "can_hit_air")})
    return out


def _tower_digest(t: dict[str, Any], tm: dict[str, Any], gold: float, *, any_fire: bool) -> dict[str, Any]:
    """One tower or holder with its topology, affordable actions and compact shortfall hints."""
    build_opts = t.get("build_options") or []
    entry: dict[str, Any] = {
        "slot": f"T{tower_slot(t)}",
        "holder_id": t.get("holder_id"),
        "tower_id": t.get("id"),
        "state": (
            "constructing"
            if t.get("constructing")
            else ("holder" if t.get("is_holder") else f"{t.get('type')}_L{t.get('level')}")
        ),
        "template": t.get("template_name"),
        "zone": tm.get("zone", "unknown"),
        "choke": bool(tm.get("is_choke_point")),
        "paths": tm.get("covered_paths", []),
        "dist_to_exit": tm.get("min_dist_to_exit"),
        "pos": t.get("pos"),
    }
    if t.get("blocked"):
        entry["blocked"] = True
        if isinstance(t.get("block_info"), dict):
            entry["block_info"] = t["block_info"]
    entry.update(pick(t, "refund_gold", "can_hit_air"))
    if isinstance(t.get("soldiers"), dict):
        entry["soldiers"] = t["soldiers"]
    if t.get("special_holder"):
        entry["special_holder"] = True
    if t.get("can_rally") or (t.get("is_holder") and tm.get("rally_candidates")):
        rally = t.get("can_rally")
        if rally:
            entry["rally_pos"] = t.get("rally_pos")
        candidates = (tm.get("rally_candidates") or [])[:2 if rally else 1]
        if not rally or not any_fire:
            candidates = [{k: v for k, v in p.items() if k not in ("covered_by", "exit_fallback")}
                          for p in candidates]
        entry["rally_candidates"] = candidates

    affordable_builds = [
        {"template": o["template"], "target": o.get("target_template"), "price": o.get("price")}
        for o in build_opts
        if o.get("affordable")
    ]
    affordable_upgrades = [
        {"template": o["template"], "price": o.get("price"), **pick(o, "can_hit_air")}
        for o in t.get("upgrade_options") or []
        if o.get("affordable")
    ]
    if t.get("manual_target") == "enemy":
        for option in t.get("power_options") or []:
            if option["power"] == "ray":
                entry["sorcerers"] = f"{option['level']}/{option['max_level']}"
    affordable_powers = [
        {"power": o["power"], "level": o.get("level"), "max_level": o.get("max_level"), "price": o.get("price")}
        for o in t.get("power_options") or []
        if o.get("affordable")
    ]
    if affordable_builds:
        entry["affordable_builds"] = affordable_builds
    elif t.get("is_holder"):
        prices = [o["price"] for o in build_opts if o.get("price") is not None]
        if prices:
            entry["min_build_cost"] = min(prices)
    if affordable_upgrades:
        entry["affordable_upgrades"] = affordable_upgrades
    if affordable_powers:
        entry["affordable_powers"] = affordable_powers

    if isinstance(t.get("special_options"), list):
        special_actions = [_special_action(so) for so in t["special_options"] if isinstance(so, dict)]
        if special_actions:
            entry["special_actions"] = special_actions
    if not t.get("is_holder") and not t.get("constructing"):
        next_upgrades = _next_upgrades(t, gold)
        if next_upgrades:
            entry["next_upgrades"] = next_upgrades
    return entry


def _compact_skills(raw_skills: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for sk in raw_skills if isinstance(raw_skills, list) else []:
        if not isinstance(sk, dict):
            continue
        kind = sk.get("kind") or "passive"
        lvl = _skill_level(sk)
        if lvl <= 0 and kind != "ultimate" and not sk.get("ready"):
            continue
        entry: dict[str, Any] = {"id": sk.get("name"), "kind": kind, "lv": lvl}
        if kind != "passive":
            entry["ready"] = bool(sk.get("ready"))
            if not entry["ready"] and sk.get("cooldown_remaining") is not None:
                entry["cd_sec"] = sk["cooldown_remaining"]
        out.append(entry)
    return out


def _hero_digest(h: dict[str, Any], near_anchor: str | None, *, in_combat: bool) -> dict[str, Any]:
    """Live hero row. Empty and cold fields are omitted to keep observe() small."""
    dead = bool(h.get("dead"))
    he: dict[str, Any] = {
        "id": h.get("id"),
        "template": h.get("template_name"),
        "hp": h.get("hp"),
        "hp_max": h.get("hp_max"),
        "dead": dead,
        "lv": h.get("lv") if h.get("lv") is not None else h.get("level"),
        "state": h.get("state") or ("dead" if dead else "idle"),
        "pos": h.get("pos"),
        "rally_pos": h.get("rally_pos"),
    }
    if near_anchor is not None:
        he["near_tower"] = near_anchor

    raw_prog = h.get("progression") if isinstance(h.get("progression"), dict) else {}
    can_level = raw_prog.get("can_level_in_stage")
    xp_pct = h.get("xp_pct") if h.get("xp_pct") is not None else raw_prog.get("xp_pct")
    if xp_pct is not None and (can_level is None or can_level is True):
        he["xp_pct"] = int(xp_pct)
    if can_level and not dead and not h.get("is_clone") and in_combat and h.get("xp_stalled_sec"):
        he["xp_stalled_sec"] = h["xp_stalled_sec"]

    idle_sec = float(h.get("idle_sec") or 0.0)
    if not dead and idle_sec > 0.0:
        he["idle_sec"] = round(idle_sec, 1)
    gap = h.get("no_contact_sec") or 0
    if (in_combat and not dead and not h.get("is_clone") and not h.get("recent_support")
            and gap >= 8 and gap > idle_sec + 1):
        he["no_contact_sec"] = gap
    he.update(_hero_timers(h))
    skills = _compact_skills(h.get("skills"))
    if skills:
        he["skills"] = skills
    return he


def _idle_note(h: dict[str, Any], near_anchor: str | None) -> str | None:
    """Only a living main hero with hp_ratio >= 0.80 that has idled for 8 seconds."""
    idle_sec = float(h.get("idle_sec") or 0.0)
    gap = h.get("no_contact_sec") or 0
    if (h.get("dead") or h.get("is_clone") or h.get("recent_support")
            or (idle_sec < 8 and (gap < 8 or h.get("state") != "idle"))):
        return None
    hp, hp_max = float(h.get("hp") or 0.0), float(h.get("hp_max") or 0.0)
    if hp_max <= 0.0 or (hp / hp_max) < 0.80:
        return None
    where = f"@{near_anchor}" if near_anchor else ""
    status = f"idle {round(idle_sec)}s" if idle_sec >= 8 else f"no contact {gap}s"
    return f"{h.get('template_name')} {status}{where} (hp {int(round((hp / hp_max) * 100))}%)"


def _hero_idle_hint(
    idle_notes: list[str],
    clusters: list[dict[str, Any]],
    enemies: list[dict[str, Any]],
    towers: list[dict[str, Any]],
) -> str:
    front_pt = None
    if clusters and isinstance(clusters[0].get("current_center"), dict):
        front_pt = clusters[0]["current_center"]
    elif enemies and isinstance(enemies[0].get("pos"), dict):
        front_pt = enemies[0]["pos"]
    front_slot = (
        _find_nearest_slot_to_point(float(front_pt["x"]), float(front_pt["y"]), towers)
        if front_pt and front_pt.get("x") is not None and front_pt.get("y") is not None
        else None
    )
    barrack_tags: list[str] = []
    for t in towers:
        if t.get("is_holder") or t.get("constructing") or not t.get("can_rally"):
            continue
        slot = tower_slot(t)
        rp = t.get("rally_pos")
        if slot is not None and isinstance(rp, dict) and rp.get("x") is not None and rp.get("y") is not None:
            barrack_tags.append(f"T{slot}({int(round(float(rp['x'])))},{int(round(float(rp['y'])))})")
            if len(barrack_tags) >= 2:
                break
    segs = [", ".join(idle_notes)]
    if front_slot:
        segs.append(f"frontline {front_slot}")
    if barrack_tags:
        segs.append("barracks " + " ".join(barrack_tags))
    return "; ".join(segs)


def _battle_digest(battle: dict[str, Any]) -> dict[str, Any]:
    digest: dict[str, Any] = {
        "level_idx": battle.get("level_idx"),
        "mode": resolve_mode_name(battle),
        "difficulty": battle.get("level_difficulty"),
        "wave": f"{battle.get('wave_group_number', 0)}/{battle.get('wave_group_total', 0)}",
        "next_wave_ready": bool(battle.get("next_wave_group_ready")),
        "lives": battle.get("lives", 0),
        "gold": battle.get("gold", 0),
        "tick": battle.get("tick", 0),
        "tick_ts": battle.get("tick_ts", 0),
        "outcome": battle.get("game_outcome"),
        **pick(battle, "max_upgrade_level"),
    }
    raw_locked = battle.get("locked_towers")
    if isinstance(raw_locked, list) and raw_locked:
        digest["locked_towers"] = raw_locked
    if battle.get("hero_enabled") is not None:
        digest["hero_enabled"] = bool(battle["hero_enabled"])
    raw_nw = battle.get("next_wave")
    if isinstance(raw_nw, dict) and raw_nw.get("ready"):
        next_wave: dict[str, Any] = {
            "wave": raw_nw.get("wave_number"),
            "paths": raw_nw.get("paths") or [],
            "enemies": raw_nw.get("enemies") or [],
        }
        if raw_nw.get("has_flying"):
            next_wave["has_flying"] = True
        next_wave.update(pick(raw_nw, "countdown_sec"))
        if (raw_nw.get("early_call_gold") or 0) > 0:
            next_wave["early_call_gold"] = raw_nw["early_call_gold"]
        digest["next_wave"] = next_wave
    return digest


def _interactable_digest(it: dict[str, Any]) -> dict[str, Any]:
    ci: dict[str, Any] = {
        "id": it.get("id"),
        "template": it.get("template_name"),
        "kind": it.get("kind"),
        "ready": bool(it.get("ready")),
        **pick(it, "target_holder_id", "required_clicks"),
    }
    if it.get("cooldown_remaining") is not None:
        ci["cd_sec"] = it["cooldown_remaining"]
    ci.update(pick(it, "pos"))
    return ci


def summarize_state(
    state: dict[str, Any],
    *,
    topology: dict[str, Any] | None = None,
    stage_note: dict[str, Any] | None = None,
    opening_loadout: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    max_threats: int = 8,
) -> dict[str, Any]:
    """Compress raw bridge `get_state()` JSON into a compact, actionable tactical digest."""
    if not state.get("in_battle") and not state.get("battle"):
        return {
            "game": state.get("game"),
            "screen": state.get("screen"),
            "in_battle": False,
            "active_slot_idx": state.get("active_slot_idx"),
            "slot_1_protected": state.get("slot_1_protected"),
            "notification_open": bool(state.get("notification_open")),
        }

    battle = state.get("battle") or {}
    towers = state.get("towers") or []
    paths = state.get("paths") or []
    enemies = state.get("enemies") or []

    topo = topology if topology is not None else analyze_tower_topology(towers, paths)
    clusters = compute_enemy_clusters(enemies, paths)

    gold = float(battle.get("gold") or 0.0)
    topo_map = topo.get("towers") or {}
    any_fire = any(t.get("attack_range") or t.get("fire_origin") for t in towers)
    tower_digest = [
        _tower_digest(t, topo_map.get(str(tower_slot(t))) or {}, gold, any_fire=any_fire) for t in towers
    ]

    hero_digest: list[dict[str, Any]] = []
    idle_notes: list[str] = []
    rallies = rally_points(towers)
    for h in state.get("heroes") or []:
        near_anchor = _resolve_hero_near_tower(h, towers, paths)
        row = _hero_digest(h, near_anchor, in_combat=bool(enemies) and not state.get("gui_hidden"))
        profile = h.get("combat_profile") or {}
        row.update(pick(profile, "can_hit_air"))
        if rallies and profile.get("ranged_range") and not row["dead"] and h.get("pos") and not h.get("is_clone"):
            row["rallies_in_range"] = [slot for slot, point in rallies.items() if in_basic_range(profile, h["pos"], point)]
        hero_digest.append(row)
        note = _idle_note(h, near_anchor) if enemies else None
        if note is not None:
            idle_notes.append(note)

    ability_digest = [
        {
            "id": a.get("id"),
            "kind": a.get("kind"),
            "target_mode": a.get("target_mode"),
            "usable": bool(a.get("usable")),
            "reason": a.get("unusable_reason"),
            "cd_rem": a.get("cooldown_remaining"),
            **pick(a, "can_hit_air"),
        }
        for a in state.get("abilities") or []
    ]

    summary: dict[str, Any] = {
        "game": state.get("game"),
        "screen": state.get("screen"),
        "in_battle": bool(state.get("in_battle")),
        "active_slot_idx": state.get("active_slot_idx"),
        "paused": bool(state.get("paused")),
        "pause_menu_open": bool(state.get("pause_menu_open")),
        "notification_open": bool(state.get("notification_open")),
        "last_auto_pause": state.get("last_auto_pause"),
        "battle": _battle_digest(battle),
        "enemy_count": len(enemies),
        "lane_pressure": _lane_pressure(paths, enemies),
        "top_threats": [_threat_digest(e) for e in top_threats(state, max_threats)],
        "strike_targets": clusters,
        "choke_slots": [f"T{h}" for h in (topo.get("choke_holders") or [])],
        "towers": tower_digest,
        "heroes": hero_digest,
        "abilities": ability_digest,
    }
    # List the common build choices once, not once per empty holder.
    air_builds = sorted({o["template"] for t in towers for o in t.get("build_options") or []
                         if o.get("can_hit_air") and o.get("template")})
    if air_builds:
        summary["air_builds"] = air_builds
    for pi, coverage in topo.get("air_coverage", {}).items():
        lane = summary["lane_pressure"].get(pi)
        if lane and (coverage["towers"] or lane["flying_count"]):
            lane["air_coverage"] = coverage
    if state.get("gui_hidden"):
        summary["gui_hidden"] = True
    hint = position_hint(state, topo, actions)
    if hint:
        summary["position_hint"] = hint
    elif idle_notes:
        summary["hero_idle_hint"] = _hero_idle_hint(idle_notes, clusters, enemies, towers)

    raw_interactables = state.get("interactables")
    if isinstance(raw_interactables, list):
        interactables = [_interactable_digest(it) for it in raw_interactables if isinstance(it, dict)]
        if interactables:
            summary["interactables"] = interactables

    if isinstance(stage_note, dict):
        scoped = note_for_loadout(stage_note, opening_loadout or build_loadout_fingerprint(state))
        summary["stage_notes"] = {
            "attempts_count": stage_note.get("attempts_count", 0),
            "best_stars": stage_note.get("best_stars", 0),
            "top_leak_facts": scoped["leak_facts"][:6],
        }

    return summary
