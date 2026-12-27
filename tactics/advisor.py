"""Low-token, cross-gen tactical state summarizer fusing live state, path topology, and stage notes."""

from __future__ import annotations

from typing import Any

from tactics.topology import analyze_tower_topology, compute_enemy_clusters


def summarize_state(
    state: dict[str, Any],
    *,
    topology: dict[str, Any] | None = None,
    stage_note: dict[str, Any] | None = None,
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
    threats = [
        {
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
        for e in enemies[:max_threats]
    ]

    # Compact tower & holder roster enriched with topology + affordable actions
    topo_map = topo.get("towers") or {}
    tower_digest: list[dict[str, Any]] = []
    for t in towers:
        hk = str(t.get("holder_id") if t.get("holder_id") is not None else t.get("id"))
        tm = topo_map.get(hk) or {}
        affordable_builds = [
            {"template": o["template"], "target": o.get("target_template"), "price": o.get("price")}
            for o in (t.get("build_options") or [])
            if o.get("affordable")
        ]
        affordable_upgrades = [
            {"template": o["template"], "price": o.get("price")}
            for o in (t.get("upgrade_options") or [])
            if o.get("affordable")
        ]
        affordable_powers = [
            {"power": o["power"], "level": o.get("level"), "max_level": o.get("max_level"), "price": o.get("price")}
            for o in (t.get("power_options") or [])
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
        if t.get("can_rally"):
            entry["rally_pos"] = t.get("rally_pos")
            entry["rally_candidates"] = (tm.get("rally_candidates") or [])[:2]
        elif t.get("is_holder") and tm.get("rally_candidates"):
            entry["rally_candidates"] = (tm.get("rally_candidates") or [])[:1]
        if affordable_builds:
            entry["affordable_builds"] = affordable_builds
        if affordable_upgrades:
            entry["affordable_upgrades"] = affordable_upgrades
        if affordable_powers:
            entry["affordable_powers"] = affordable_powers
        tower_digest.append(entry)

    # Compact heroes & abilities
    hero_digest = [
        {
            "id": h.get("id"),
            "template": h.get("template_name"),
            "hp": h.get("hp"),
            "hp_max": h.get("hp_max"),
            "dead": bool(h.get("dead")),
            "level": h.get("level"),
            "pos": h.get("pos"),
            "rally_pos": h.get("rally_pos"),
        }
        for h in heroes
    ]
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

    summary: dict[str, Any] = {
        "game": state.get("game"),
        "screen": state.get("screen"),
        "in_battle": bool(state.get("in_battle")),
        "active_slot_idx": state.get("active_slot_idx"),
        "paused": bool(state.get("paused")),
        "pause_menu_open": bool(state.get("pause_menu_open")),
        "notification_open": bool(state.get("notification_open")),
        "last_auto_pause": state.get("last_auto_pause"),
        "battle": {
            "level_idx": battle.get("level_idx"),
            "mode": battle.get("level_mode"),
            "difficulty": battle.get("level_difficulty"),
            "wave": f"{battle.get('wave_group_number', 0)}/{battle.get('wave_group_total', 0)}",
            "next_wave_ready": bool(battle.get("next_wave_group_ready")),
            "lives": battle.get("lives", 0),
            "gold": battle.get("gold", 0),
            "tick": battle.get("tick", 0),
            "tick_ts": battle.get("tick_ts", 0),
            "outcome": battle.get("game_outcome"),
        },
        "enemy_count": len(enemies),
        "lane_pressure": lane_pressure,
        "top_threats": threats,
        "strike_targets": clusters,
        "choke_slots": [f"T{h}" for h in (topo.get("choke_holders") or [])],
        "towers": tower_digest,
        "heroes": hero_digest,
        "abilities": ability_digest,
    }

    if isinstance(stage_note, dict):
        summary["stage_notes"] = {
            "attempts_count": stage_note.get("attempts_count", 0),
            "best_stars": stage_note.get("best_stars", 0),
            "top_leak_facts": (stage_note.get("leak_facts") or [])[:6],
        }

    return summary
