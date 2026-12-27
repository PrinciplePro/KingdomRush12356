"""Low-token, cross-gen tactical state summarizer fusing live state, path topology, and stage notes."""

from __future__ import annotations

import math
from typing import Any

from tactics.notes import build_loadout_fingerprint, note_for_loadout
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
        hk = t.get("holder_id") if t.get("holder_id") is not None else t.get("id")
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
        hk = t.get("holder_id") if t.get("holder_id") is not None else t.get("id")
        tp = t.get("pos")
        if hk is None or not isinstance(tp, dict) or tp.get("x") is None or tp.get("y") is None:
            continue
        d = math.hypot(x - float(tp["x"]), y - float(tp["y"]))
        if d < best_d:
            best_d = d
            best_slot = f"T{hk}"
    return best_slot


def build_loadout_report(state: dict[str, Any]) -> dict[str, Any]:
    """Build cold static opening dossier for `inspect(target='loadout')` (rules, upgrades, self-describing hero cards, abilities)."""
    battle = state.get("battle") or {}
    game_id = str(state.get("game") or "").lower()
    mode_name = resolve_mode_name(battle)
    lives_max = battle.get("lives_max")
    if lives_max is None and isinstance(mode_name, str):
        lives_max = _DEFAULT_LIVES_MAX.get(mode_name)

    raw_families = battle.get("tower_families")
    tower_families: list[dict[str, Any]] = []
    allowed_families: list[str] = []
    disabled_families: list[str] = []
    if isinstance(raw_families, list):
        for fam in raw_families:
            if not isinstance(fam, dict) or not fam.get("family"):
                continue
            fname = str(fam["family"])
            allowed = bool(fam.get("allowed"))
            fentry: dict[str, Any] = {
                "family": fname,
                "allowed": allowed,
            }
            if fam.get("max_tier") is not None:
                fentry["max_tier"] = int(fam["max_tier"])
            if fam.get("allowed_specializations"):
                fentry["allowed_specializations"] = list(fam["allowed_specializations"])
            if fam.get("locked_specializations"):
                fentry["locked_specializations"] = list(fam["locked_specializations"])
            tower_families.append(fentry)
            if allowed:
                allowed_families.append(fname)
            else:
                disabled_families.append(fname)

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
    if tower_families:
        rules["allowed_tower_families"] = allowed_families
        rules["disabled_tower_families"] = disabled_families
        rules["tower_families"] = tower_families

    raw_upg = battle.get("upgrades")
    if isinstance(raw_upg, dict):
        cap = raw_upg.get("cap")
        raw_map = dict(raw_upg["raw"]) if isinstance(raw_upg.get("raw"), dict) else {}
        eff_map = dict(raw_upg["effective"]) if isinstance(raw_upg.get("effective"), dict) else {}
        capped_keys = [str(k) for k in (raw_upg.get("capped") or [])]
        capped_details = [
            {"key": k, "raw": raw_map[k], "effective": eff_map[k]}
            for k in capped_keys
            if k in raw_map and k in eff_map
        ]
        upgrades_report: dict[str, Any] = {
            "cap": cap,
            "effective": eff_map,
            "raw": raw_map,
            "capped": capped_keys,
        }
        if capped_details:
            upgrades_report["capped_details"] = capped_details
    else:
        raw_map = {}
        eff_map = {}
        upgrades_report = {
            "cap": battle.get("max_upgrade_level"),
            "effective": {},
            "raw": {},
            "capped": [],
        }

    heroes_report: list[dict[str, Any]] = []
    for h in state.get("heroes") or []:
        if not isinstance(h, dict):
            continue
        is_clone = bool(h.get("is_clone"))
        raw_prog = h.get("progression") if isinstance(h.get("progression"), dict) else {}
        raw_lv = h.get("lv") if h.get("lv") is not None else h.get("level")
        prog_lv = int(raw_prog.get("lv") if raw_prog.get("lv") is not None else (raw_lv if raw_lv is not None else 1))
        prog_max_lv = int(raw_prog.get("max_lv") if raw_prog.get("max_lv") is not None else 10)
        prog_mode = str(raw_prog.get("mode") or ("stage_reset" if game_id == "kr1" else "persistent"))
        can_level = (
            bool(raw_prog["can_level_in_stage"])
            if "can_level_in_stage" in raw_prog
            else ((not is_clone) and prog_lv < prog_max_lv)
        )
        progression: dict[str, Any] = {
            "mode": prog_mode,
            "lv": prog_lv,
            "max_lv": prog_max_lv,
            "can_level_in_stage": can_level,
        }
        xp_pct = raw_prog.get("xp_pct") if raw_prog.get("xp_pct") is not None else h.get("xp_pct")
        if can_level and xp_pct is not None:
            progression["xp_pct"] = int(xp_pct)

        raw_cp = h.get("combat_profile") if isinstance(h.get("combat_profile"), dict) else {}
        combat_profile: dict[str, Any] = {}
        hp_max_val = raw_cp.get("hp_max") if raw_cp.get("hp_max") is not None else h.get("hp_max")
        if hp_max_val is not None:
            combat_profile["hp_max"] = hp_max_val
        if "armor" in raw_cp and raw_cp["armor"] is not None:
            combat_profile["armor"] = raw_cp["armor"]
        if "magic_armor" in raw_cp and raw_cp["magic_armor"] is not None:
            combat_profile["magic_armor"] = raw_cp["magic_armor"]
        if raw_cp.get("respawn_sec") is not None:
            combat_profile["respawn_sec"] = raw_cp["respawn_sec"]
        if raw_cp.get("melee_dmg_avg") is not None:
            combat_profile["melee_dmg_avg"] = raw_cp["melee_dmg_avg"]
        if raw_cp.get("ranged_dmg_avg") is not None:
            combat_profile["ranged_dmg_avg"] = raw_cp["ranged_dmg_avg"]
        if raw_cp.get("ranged_range") is not None:
            combat_profile["ranged_range"] = raw_cp["ranged_range"]
        if "can_hit_air" in raw_cp:
            combat_profile["can_hit_air"] = bool(raw_cp["can_hit_air"])
        if raw_cp.get("move_speed") is not None:
            combat_profile["move_speed"] = raw_cp["move_speed"]
        if raw_cp.get("is_flying"):
            combat_profile["is_flying"] = True
        if raw_cp.get("can_teleport"):
            combat_profile["can_teleport"] = True

        he: dict[str, Any] = {
            "id": h.get("id"),
            "template": h.get("template_name"),
            "hp": h.get("hp"),
            "hp_max": h.get("hp_max"),
            "dead": bool(h.get("dead")),
            "combat_profile": combat_profile,
            "progression": progression,
        }
        if h.get("name"):
            he["name"] = h["name"]
        if h.get("special_summary"):
            he["special_summary"] = h["special_summary"]
        if is_clone:
            he["is_clone"] = True
            if h.get("remaining_sec") is not None:
                he["remaining_sec"] = h["remaining_sec"]
        if he["dead"] and h.get("revive_remaining_sec") is not None:
            he["revive_sec"] = h["revive_remaining_sec"]

        skills_full: list[dict[str, Any]] = []
        for sk in h.get("skills") or []:
            if not isinstance(sk, dict):
                continue
            sk_id = sk.get("name") or sk.get("id")
            raw_kind = sk.get("kind") or "passive"
            lvl = int(sk.get("level") if sk.get("level") is not None else (sk.get("lv") or 0))
            is_kr3_ult = (raw_kind == "ultimate" and sk.get("controller_name") is not None)

            # Refinement #3: KR2/KR3 persistent unlearned skills (lv==0, non-ultimate) emit ONLY id & lv:0.
            if prog_mode == "persistent" and lvl <= 0 and not is_kr3_ult:
                skills_full.append({"id": sk_id, "lv": 0})
                continue

            if raw_kind == "ultimate":
                loadout_kind = "active"
            elif raw_kind == "active":
                loadout_kind = "auto_cast"
            else:
                loadout_kind = raw_kind

            max_lv = int(sk.get("max_level") if sk.get("max_level") is not None else max(3, lvl))
            se: dict[str, Any] = {
                "id": sk_id,
                "lv": lvl,
                "max_lv": max_lv,
                "kind": loadout_kind,
            }
            if lvl <= 0 and sk.get("unlock_lv") is not None:
                se["unlock_lv"] = int(sk["unlock_lv"])
            if sk.get("controller_name") is not None:
                se["controller_name"] = sk["controller_name"]
            if loadout_kind != "passive":
                if lvl > 0 or is_kr3_ult:
                    se["ready"] = bool(sk.get("ready"))
                if sk.get("cooldown_total") is not None:
                    se["cd_total"] = sk["cooldown_total"]
                if (lvl > 0 or is_kr3_ult) and sk.get("cooldown_remaining") is not None:
                    se["cd_sec"] = sk["cooldown_remaining"]
            raw_params = sk.get("params")
            if isinstance(raw_params, dict) and raw_params:
                se["params"] = raw_params
            desc = _clean_desc(sk.get("desc"), max_chars=110)
            if desc is not None:
                se["desc"] = desc
            skills_full.append(se)
        he["skills"] = skills_full
        heroes_report.append(he)

    abilities_report: list[dict[str, Any]] = []
    for a in state.get("abilities") or []:
        if not isinstance(a, dict):
            continue
        ae: dict[str, Any] = {
            "slot": a.get("slot"),
            "id": a.get("id"),
            "kind": a.get("kind"),
            "target_mode": a.get("target_mode"),
            "usable": bool(a.get("usable")),
            "reason": a.get("unusable_reason"),
            "cd_total": a.get("cooldown_total"),
            "cd_sec": a.get("cooldown_remaining"),
        }
        if a.get("controller_name") is not None:
            ae["controller_name"] = a["controller_name"]
        uclass = a.get("upgrade_class")
        if uclass is None:
            if a.get("id") == "power_2" and "reinforcements" in eff_map:
                uclass = "reinforcements"
            elif a.get("id") == "power_1":
                if "thunder" in eff_map:
                    uclass = "thunder"
                elif "rain" in eff_map:
                    uclass = "rain"
        if uclass is not None:
            ae["upgrade_class"] = uclass
            eff_lv = a.get("upgrade_level") if a.get("upgrade_level") is not None else eff_map.get(uclass)
            raw_lv = a.get("upgrade_raw_level") if a.get("upgrade_raw_level") is not None else raw_map.get(uclass)
            if eff_lv is not None:
                ae["upgrade_level"] = eff_lv
            if raw_lv is not None:
                ae["upgrade_raw_level"] = raw_lv
        abilities_report.append(ae)

    return {
        "rules": rules,
        "upgrades": upgrades_report,
        "heroes": heroes_report,
        "abilities": abilities_report,
    }


def summarize_state(
    state: dict[str, Any],
    *,
    topology: dict[str, Any] | None = None,
    stage_note: dict[str, Any] | None = None,
    opening_loadout: dict[str, Any] | None = None,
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
    heroes = state.get("heroes") or []
    abilities = state.get("abilities") or []

    topo = topology if topology is not None else analyze_tower_topology(towers, paths)
    clusters = compute_enemy_clusters(enemies, paths)

    # Lane pressure digest per active path
    lane_pressure: dict[str, dict[str, Any]] = {}
    for p in paths:
        if p.get("active", True):
            lane_pressure[str(p["path_index"])] = {
                "enemy_count": 0,
                "total_hp": 0.0,
                "closest_nodes_to_goal": None,
                "flying_count": 0,
                "armored_count": 0,
                "magic_res_count": 0,
            }
    for e in enemies:
        pk = str(e.get("path_index") if e.get("path_index") is not None else "unknown")
        lp = lane_pressure.setdefault(
            pk,
            {
                "enemy_count": 0,
                "total_hp": 0.0,
                "closest_nodes_to_goal": None,
                "flying_count": 0,
                "armored_count": 0,
                "magic_res_count": 0,
            },
        )
        lp["enemy_count"] += 1
        lp["total_hp"] = round(lp["total_hp"] + float(e.get("hp") or 0.0), 1)
        ntg = e.get("nodes_to_goal")
        if ntg is not None:
            if lp["closest_nodes_to_goal"] is None or ntg < lp["closest_nodes_to_goal"]:
                lp["closest_nodes_to_goal"] = ntg
        if e.get("flying"):
            lp["flying_count"] += 1
        if float(e.get("armor") or 0.0) >= 0.4:
            lp["armored_count"] += 1
        if float(e.get("magic_armor") or 0.0) >= 0.4:
            lp["magic_res_count"] += 1

    # Compact top threats (already sorted by nodes_to_goal ascending from bridge)
    threats: list[dict[str, Any]] = []
    for e in enemies[:max_threats]:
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
        }
        if e.get("blocked"):
            threat["blocked"] = True
        if e.get("stunned"):
            threat["stunned"] = True
        sf = e.get("slow_factor")
        if sf is not None and float(sf) < 0.999:
            threat["slow_factor"] = sf
        if e.get("is_boss"):
            threat["is_boss"] = True
        if e.get("is_miniboss"):
            threat["is_miniboss"] = True
        if e.get("ranged"):
            threat["ranged"] = True
        if e.get("stealth"):
            threat["stealth"] = True
        imm = e.get("immune_to")
        if imm:
            threat["immune_to"] = imm
        threats.append(threat)

    # Compact tower & holder roster enriched with topology + affordable actions & compact shortfall hints
    cur_gold = float(battle.get("gold") or 0.0)
    topo_map = topo.get("towers") or {}
    tower_digest: list[dict[str, Any]] = []
    for t in towers:
        hk = str(t.get("holder_id") if t.get("holder_id") is not None else t.get("id"))
        tm = topo_map.get(hk) or {}
        build_opts = t.get("build_options") or []
        upgrade_opts = t.get("upgrade_options") or []
        power_opts = t.get("power_options") or []

        affordable_builds = [
            {"template": o["template"], "target": o.get("target_template"), "price": o.get("price")}
            for o in build_opts
            if o.get("affordable")
        ]
        affordable_upgrades = [
            {"template": o["template"], "price": o.get("price")}
            for o in upgrade_opts
            if o.get("affordable")
        ]
        affordable_powers = [
            {"power": o["power"], "level": o.get("level"), "max_level": o.get("max_level"), "price": o.get("price")}
            for o in power_opts
            if o.get("affordable")
        ]
        entry: dict[str, Any] = {
            "slot": f"T{hk}",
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
        if t.get("refund_gold") is not None:
            entry["refund_gold"] = t["refund_gold"]
        if isinstance(t.get("soldiers"), dict):
            entry["soldiers"] = t["soldiers"]
        if t.get("special_holder"):
            entry["special_holder"] = True
        if t.get("can_rally") or (t.get("is_holder") and tm.get("rally_candidates")):
            rally = t.get("can_rally")
            if rally:
                entry["rally_pos"] = t.get("rally_pos")
            candidates = (tm.get("rally_candidates") or [])[:2 if rally else 1]
            if not rally or not any(tower.get("attack_range") or tower.get("fire_origin") for tower in towers):
                candidates = [{k: v for k, v in p.items() if k not in ("covered_by", "exit_fallback")}
                              for p in candidates]
            entry["rally_candidates"] = candidates
        if affordable_builds:
            entry["affordable_builds"] = affordable_builds
        elif t.get("is_holder") and build_opts:
            prices = [o["price"] for o in build_opts if o.get("price") is not None]
            if prices:
                entry["min_build_cost"] = min(prices)
        if affordable_upgrades:
            entry["affordable_upgrades"] = affordable_upgrades
        if affordable_powers:
            entry["affordable_powers"] = affordable_powers

        raw_special = t.get("special_options")
        if isinstance(raw_special, list) and raw_special:
            special_actions: list[dict[str, Any]] = []
            for so in raw_special:
                if not isinstance(so, dict):
                    continue
                sa: dict[str, Any] = {
                    "action": so.get("action"),
                    "ready": bool(so.get("ready")),
                }
                if so.get("soldier") is not None:
                    sa["soldier"] = so["soldier"]
                if so.get("attack_index") is not None:
                    sa["attack_index"] = so["attack_index"]
                if so.get("price") is not None:
                    sa["price"] = so["price"]
                if so.get("affordable") is not None:
                    sa["affordable"] = bool(so["affordable"])
                if so.get("needs_point") is not None:
                    sa["needs_point"] = bool(so["needs_point"])
                if so.get("soldiers_max") is not None and so.get("soldiers_max"):
                    sa["soldiers"] = f"{so.get('soldiers_current', 0)}/{so['soldiers_max']}"
                if so.get("cooldown_remaining") is not None:
                    sa["cd_sec"] = so["cooldown_remaining"]
                if so.get("reason") is not None:
                    sa["reason"] = so["reason"]
                special_actions.append(sa)
            if special_actions:
                entry["special_actions"] = special_actions

        if not t.get("is_holder") and not t.get("constructing"):
            next_upgrades: list[dict[str, Any]] = []
            for o in upgrade_opts:
                if not o.get("affordable") and o.get("price") is not None:
                    p_val = int(o["price"])
                    next_upgrades.append(
                        {"template": o["template"], "price": p_val, "need": max(0, int(round(p_val - cur_gold)))}
                    )
            for o in power_opts:
                if not o.get("affordable") and not o.get("maxed") and o.get("price") is not None:
                    p_val = int(o["price"])
                    next_upgrades.append(
                        {"power": o["power"], "price": p_val, "need": max(0, int(round(p_val - cur_gold)))}
                    )
            if next_upgrades:
                entry["next_upgrades"] = next_upgrades
        tower_digest.append(entry)

    # Compact heroes & abilities (strictly omit empty/cold fields to keep observe() small)
    hero_digest: list[dict[str, Any]] = []
    idle_hint_parts: list[str] = []
    for h in heroes:
        dead = bool(h.get("dead"))
        lv_val = h.get("lv") if h.get("lv") is not None else h.get("level")
        h_state = h.get("state") or ("dead" if dead else "idle")
        near_anchor = _resolve_hero_near_tower(h, towers, paths)
        he: dict[str, Any] = {
            "id": h.get("id"),
            "template": h.get("template_name"),
            "hp": h.get("hp"),
            "hp_max": h.get("hp_max"),
            "dead": dead,
            "lv": lv_val,
            "state": h_state,
            "pos": h.get("pos"),
            "rally_pos": h.get("rally_pos"),
        }
        if near_anchor is not None:
            he["near_tower"] = near_anchor

        raw_prog = h.get("progression") if isinstance(h.get("progression"), dict) else None
        can_level = raw_prog.get("can_level_in_stage") if raw_prog is not None else None
        xp_pct = h.get("xp_pct") if h.get("xp_pct") is not None else (raw_prog.get("xp_pct") if raw_prog else None)
        if xp_pct is not None and (can_level is None or can_level is True):
            he["xp_pct"] = int(xp_pct)
        if (can_level and not dead and not h.get("is_clone") and enemies
                and not state.get("gui_hidden") and h.get("xp_stalled_sec")):
            he["xp_stalled_sec"] = h["xp_stalled_sec"]

        idle_sec = float(h.get("idle_sec") or 0.0)
        if not dead and idle_sec > 0.0:
            he["idle_sec"] = round(idle_sec, 1)

        if h.get("is_clone"):
            he["is_clone"] = True
            if h.get("remaining_sec") is not None:
                he["remaining_sec"] = h["remaining_sec"]
        if dead and h.get("revive_remaining_sec") is not None:
            he["revive_sec"] = h["revive_remaining_sec"]
        raw_skills = h.get("skills")
        if isinstance(raw_skills, list) and raw_skills:
            compact_skills: list[dict[str, Any]] = []
            for sk in raw_skills:
                if not isinstance(sk, dict):
                    continue
                sk_kind = sk.get("kind") or "passive"
                lvl = int(sk.get("level") if sk.get("level") is not None else (sk.get("lv") or 0))
                if lvl <= 0 and sk_kind != "ultimate" and not sk.get("ready"):
                    continue
                if sk_kind == "passive":
                    compact_skills.append({"id": sk.get("name"), "kind": "passive", "lv": lvl})
                else:
                    se: dict[str, Any] = {
                        "id": sk.get("name"),
                        "kind": sk_kind,
                        "lv": lvl,
                        "ready": bool(sk.get("ready")),
                    }
                    if not se["ready"] and sk.get("cooldown_remaining") is not None:
                        se["cd_sec"] = sk["cooldown_remaining"]
                    compact_skills.append(se)
            if compact_skills:
                he["skills"] = compact_skills
        hero_digest.append(he)

        # Trigger compact hero_idle_hint ONLY when enemies active, alive non-clone, hp_ratio>=0.80, idle_sec>=8
        if enemies and (not dead) and (not h.get("is_clone")) and idle_sec >= 8.0:
            hp_v = float(h.get("hp") or 0.0)
            hp_m = float(h.get("hp_max") or 0.0)
            if hp_m > 0.0 and (hp_v / hp_m) >= 0.80:
                hp_pct = int(round((hp_v / hp_m) * 100))
                loc_str = f"@{near_anchor}" if near_anchor else ""
                idle_hint_parts.append(f"{h.get('template_name')} idle {int(round(idle_sec))}s{loc_str} (hp {hp_pct}%)")

    hero_idle_hint: str | None = None
    if idle_hint_parts:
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
            hk = t.get("holder_id") if t.get("holder_id") is not None else t.get("id")
            rp = t.get("rally_pos")
            if hk is not None and isinstance(rp, dict) and rp.get("x") is not None and rp.get("y") is not None:
                barrack_tags.append(f"T{hk}({int(round(float(rp['x'])))},{int(round(float(rp['y'])))})")
                if len(barrack_tags) >= 2:
                    break
        segs = [", ".join(idle_hint_parts)]
        if front_slot:
            segs.append(f"frontline {front_slot}")
        if barrack_tags:
            segs.append("barracks " + " ".join(barrack_tags))
        hero_idle_hint = "; ".join(segs)
    ability_digest = [
        {
            "id": a.get("id"),
            "kind": a.get("kind"),
            "target_mode": a.get("target_mode"),
            "usable": bool(a.get("usable")),
            "reason": a.get("unusable_reason"),
            "cd_rem": a.get("cooldown_remaining"),
        }
        for a in abilities
    ]

    battle_digest: dict[str, Any] = {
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
    }
    if battle.get("max_upgrade_level") is not None:
        battle_digest["max_upgrade_level"] = battle["max_upgrade_level"]
    raw_locked = battle.get("locked_towers")
    if isinstance(raw_locked, list) and raw_locked:
        battle_digest["locked_towers"] = raw_locked
    if battle.get("hero_enabled") is not None:
        battle_digest["hero_enabled"] = bool(battle["hero_enabled"])
    raw_nw = battle.get("next_wave")
    if isinstance(raw_nw, dict) and raw_nw.get("ready"):
        nw_digest: dict[str, Any] = {
            "wave": raw_nw.get("wave_number"),
            "paths": raw_nw.get("paths") or [],
            "enemies": raw_nw.get("enemies") or [],
        }
        if raw_nw.get("has_flying"):
            nw_digest["has_flying"] = True
        if raw_nw.get("countdown_sec") is not None:
            nw_digest["countdown_sec"] = raw_nw["countdown_sec"]
        if (raw_nw.get("early_call_gold") or 0) > 0:
            nw_digest["early_call_gold"] = raw_nw["early_call_gold"]
        battle_digest["next_wave"] = nw_digest

    summary: dict[str, Any] = {
        "game": state.get("game"),
        "screen": state.get("screen"),
        "in_battle": bool(state.get("in_battle")),
        "active_slot_idx": state.get("active_slot_idx"),
        "paused": bool(state.get("paused")),
        "pause_menu_open": bool(state.get("pause_menu_open")),
        "notification_open": bool(state.get("notification_open")),
        "last_auto_pause": state.get("last_auto_pause"),
        "battle": battle_digest,
        "enemy_count": len(enemies),
        "lane_pressure": lane_pressure,
        "top_threats": threats,
        "strike_targets": clusters,
        "choke_slots": [f"T{h}" for h in (topo.get("choke_holders") or [])],
        "towers": tower_digest,
        "heroes": hero_digest,
        "abilities": ability_digest,
    }
    if state.get("gui_hidden"):
        summary["gui_hidden"] = True
    if hero_idle_hint is not None:
        summary["hero_idle_hint"] = hero_idle_hint

    raw_interactables = state.get("interactables")
    if isinstance(raw_interactables, list) and raw_interactables:
        compact_inter: list[dict[str, Any]] = []
        for it in raw_interactables:
            if not isinstance(it, dict):
                continue
            ci: dict[str, Any] = {
                "id": it.get("id"),
                "template": it.get("template_name"),
                "kind": it.get("kind"),
                "ready": bool(it.get("ready")),
            }
            if it.get("target_holder_id") is not None:
                ci["target_holder_id"] = it["target_holder_id"]
            if it.get("required_clicks") is not None:
                ci["required_clicks"] = it["required_clicks"]
            if it.get("cooldown_remaining") is not None:
                ci["cd_sec"] = it["cooldown_remaining"]
            if it.get("pos") is not None:
                ci["pos"] = it["pos"]
            compact_inter.append(ci)
        if compact_inter:
            summary["interactables"] = compact_inter

    if isinstance(stage_note, dict):
        scoped = note_for_loadout(stage_note, opening_loadout or build_loadout_fingerprint(state))
        summary["stage_notes"] = {
            "attempts_count": stage_note.get("attempts_count", 0),
            "best_stars": stage_note.get("best_stars", 0),
            "top_leak_facts": scoped["leak_facts"][:6],
        }

    return summary
