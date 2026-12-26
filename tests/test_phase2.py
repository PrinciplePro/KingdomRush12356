"""Offline verification suite for Phase 2:
- Real KR3 LuaJIT 2.0.4 (lua51.dll) tests for event_log, signals, Boss multi-life leaks, and all 7 auto-pause triggers
- Pure-Python tests for topology, blackbox, dimension-isolated notes, advisor, and Pillow 2D tactical visualizer
"""

from __future__ import annotations

import ctypes
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import load_note, note_path_for, update_note_from_analysis
from tactics.topology import analyze_tower_topology, compute_enemy_clusters
from tactics.visualizer import render_tactical_map

KRO_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush Origins")
KRO_LUA_DLL = KRO_DIR / "lua51.dll"
KRO_EXE = KRO_DIR / "Kingdom Rush Origins.exe"
LUA_ADAPTER = REPO_ROOT / "adapters" / "kr3" / "kr_ai_bridge.lua"


def make_realistic_kr3_state() -> dict:
    """Representative 2-path KR3 state matching real Stage 1/2 world coordinates."""
    path1_wps = [{"ni": i * 5 + 1, "x": 80 + i * 80, "y": 540 - (i * 22 if i < 5 else 110 + (i - 5) * 45)} for i in range(11)]
    path2_wps = [{"ni": i * 5 + 1, "x": 80 + i * 80, "y": 200 + (i * 28 if i < 5 else 140 - (i - 5) * 20)} for i in range(11)]
    return {
        "game": "kr3",
        "screen": "game",
        "in_battle": True,
        "active_slot_idx": 3,
        "slot_1_protected": False,
        "paused": True,
        "pause_menu_open": False,
        "notification_open": False,
        "last_auto_pause": {"reason": "leak_danger", "wave": 3, "tick": 2400},
        "battle": {
            "level_idx": 1,
            "level_mode": 1,
            "level_difficulty": 2,
            "wave_group_number": 3,
            "wave_group_total": 6,
            "waves_finished": False,
            "next_wave_group_ready": False,
            "lives": 17,
            "gold": 215,
            "score": 450,
            "tick": 2400,
            "tick_ts": 40.0,
            "game_outcome": None,
        },
        "paths": [
            {"path_index": 1, "active": True, "node_count": 55, "start_pos": path1_wps[0], "exit_pos": path1_wps[-1], "waypoints": path1_wps},
            {"path_index": 2, "active": True, "node_count": 55, "start_pos": path2_wps[0], "exit_pos": path2_wps[-1], "waypoints": path2_wps},
        ],
        "towers": [
            {
                "id": 1, "holder_id": "29", "template_name": "tower_barrack_2", "type": "barrack", "level": 2,
                "is_holder": False, "constructing": False, "blocked": False,
                "pos": {"x": 520, "y": 390}, "range_offset": {"x": 0, "y": 0},
                "attack_range": None, "rally_range": 145, "can_rally": True, "rally_pos": {"x": 490, "y": 355},
                "spent": 260, "can_be_sold": True,
                "build_options": [], "upgrade_options": [{"template": "tower_barrack_3", "price": 230, "affordable": False}], "power_options": [],
            },
            {
                "id": 2, "holder_id": "31", "template_name": "tower_archer_1", "type": "archer", "level": 1,
                "is_holder": False, "constructing": False, "blocked": False,
                "pos": {"x": 360, "y": 510}, "range_offset": {"x": 0, "y": 0},
                "attack_range": 180, "rally_range": None, "can_rally": False, "rally_pos": None,
                "spent": 70, "can_be_sold": True,
                "build_options": [], "upgrade_options": [{"template": "tower_archer_2", "price": 110, "affordable": True}], "power_options": [],
            },
            {
                "id": 3, "holder_id": "33", "template_name": "tower_mage_1", "type": "mage", "level": 1,
                "is_holder": False, "constructing": False, "blocked": False,
                "pos": {"x": 680, "y": 330}, "range_offset": {"x": 0, "y": 0},
                "attack_range": 170, "rally_range": None, "can_rally": False, "rally_pos": None,
                "spent": 100, "can_be_sold": True,
                "build_options": [], "upgrade_options": [{"template": "tower_mage_2", "price": 160, "affordable": True}], "power_options": [],
            },
            {
                "id": 4, "holder_id": "35", "template_name": "tower_holder", "type": "holder", "level": 1,
                "is_holder": True, "constructing": False, "blocked": False,
                "pos": {"x": 480, "y": 360}, "range_offset": {"x": 0, "y": 0},
                "attack_range": None, "rally_range": None, "can_rally": False, "rally_pos": None,
                "spent": 0, "can_be_sold": False,
                "build_options": [
                    {"template": "tower_build_archer", "target_template": "tower_archer_1", "price": 70, "affordable": True},
                    {"template": "tower_build_mage", "target_template": "tower_mage_1", "price": 100, "affordable": True},
                ],
                "upgrade_options": [], "power_options": [],
            },
            {
                "id": 5, "holder_id": "37", "template_name": "tower_holder", "type": "holder", "level": 1,
                "is_holder": True, "constructing": False, "blocked": False,
                "pos": {"x": 200, "y": 140}, "range_offset": {"x": 0, "y": 0},
                "attack_range": None, "rally_range": None, "can_rally": False, "rally_pos": None,
                "spent": 0, "can_be_sold": False,
                "build_options": [
                    {"template": "tower_build_archer", "target_template": "tower_archer_1", "price": 70, "affordable": True},
                ],
                "upgrade_options": [], "power_options": [],
            },
        ],
        "heroes": [
            {
                "id": 10, "template_name": "hero_elves_archer",
                "pos": {"x": 540, "y": 340}, "hp": 290, "hp_max": 350, "dead": False,
                "level": 2, "xp": 500, "rally_pos": {"x": 540, "y": 340}, "skills": [],
            }
        ],
        "abilities": [
            {"slot": 1, "id": "power_1", "kind": "spell", "target_mode": "point", "usable": True, "unusable_reason": None, "cooldown_remaining": 0},
            {"slot": 2, "id": "power_2", "kind": "reinforcements", "target_mode": "point", "usable": False, "unusable_reason": "ABILITY_COOLDOWN", "cooldown_remaining": 7.5},
            {"slot": 3, "id": "power_3", "kind": "hero_ultimate", "target_mode": "point", "usable": True, "unusable_reason": None, "cooldown_remaining": 0},
        ],
        "enemies": [
            {"id": 101, "template_name": "enemy_gnoll_reaver", "pos": {"x": 400, "y": 452}, "hp": 70, "hp_max": 90, "armor": 0.0, "magic_armor": 0.0, "flying": False, "lives_cost": 1, "speed": 45, "path_index": 1, "nodes_to_goal": 22},
            {"id": 102, "template_name": "enemy_hyena", "pos": {"x": 420, "y": 445}, "hp": 55, "hp_max": 80, "armor": 0.5, "magic_armor": 0.0, "flying": False, "lives_cost": 1, "speed": 60, "path_index": 1, "nodes_to_goal": 20},
            {"id": 103, "template_name": "enemy_gnoll_burner", "pos": {"x": 435, "y": 440}, "hp": 110, "hp_max": 110, "armor": 0.0, "magic_armor": 0.5, "flying": False, "lives_cost": 1, "speed": 40, "path_index": 1, "nodes_to_goal": 19},
            {"id": 104, "template_name": "enemy_perython", "pos": {"x": 700, "y": 290}, "hp": 80, "hp_max": 120, "armor": 0.0, "magic_armor": 0.0, "flying": True, "lives_cost": 1, "speed": 55, "path_index": 2, "nodes_to_goal": 10},
        ],
    }


@unittest.skipUnless(KRO_LUA_DLL.exists() and KRO_EXE.exists(), "KRO LuaJIT DLL not available")
class TestLuaJIT204Phase2EventsAndAutoPause(unittest.TestCase):
    def test_event_log_signals_boss_leak_and_all_7_auto_pause_triggers(self) -> None:
        lua = ctypes.CDLL(str(KRO_LUA_DLL))
        lua.luaL_newstate.restype = ctypes.c_void_p
        lua.luaL_openlibs.argtypes = [ctypes.c_void_p]
        lua.luaL_loadbuffer.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
        lua.luaL_loadbuffer.restype = ctypes.c_int
        lua.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lua.lua_pcall.restype = ctypes.c_int
        lua.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        lua.lua_tolstring.restype = ctypes.c_char_p
        lua.lua_setfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        lua.lua_close.argtypes = [ctypes.c_void_p]

        LUA_GLOBALSINDEX = -10002
        L = lua.luaL_newstate()
        self.assertIsNotNone(L)
        try:
            lua.luaL_openlibs(L)
            with zipfile.ZipFile(KRO_EXE, "r") as zf:
                json_bc = zf.read("lib/json.lua")
            self.assertEqual(lua.luaL_loadbuffer(L, json_bc, len(json_bc), b"@lib/json.lua"), 0)
            self.assertEqual(lua.lua_pcall(L, 0, 1, 0), 0)
            lua.lua_setfield(L, LUA_GLOBALSINDEX, b"_REAL_JSON")

            adapter_path_lua = str(LUA_ADAPTER).replace("\\", "/")
            harness = f"""
package.loaded["json"] = _REAL_JSON

local mock_server = {{
    setoption = function() return 1 end,
    bind = function() return 1 end,
    listen = function() return 1 end,
    settimeout = function() return 1 end,
    accept = function() return nil, "timeout" end,
    close = function() end,
}}
package.loaded["socket"] = {{ tcp = function() return mock_server end }}

-- Real-style hump.signal mock with register & emit
local sig_handlers = {{}}
local sig_reg_count = 0
local mock_sig = {{
    register = function(name, fn)
        sig_reg_count = sig_reg_count + 1
        sig_handlers[name] = sig_handlers[name] or {{}}
        table.insert(sig_handlers[name], fn)
    end,
    emit = function(name, ...)
        for _, fn in ipairs(sig_handlers[name] or {{}}) do
            fn(...)
        end
    end,
}}
package.loaded["hump.signal"] = mock_sig

KR_GAME = "kr3"
F_FLYING = 1024
version = {{ string = "kr3-desktop-6.4.46" }}
package.loaded["storage"] = {{ active_slot_idx = 3 }}
package.loaded["data.tower_menus_data"] = {{}}
package.loaded["entity_db"] = {{ get_template = function() return nil end }}
package.loaded["path_db"] = {{
    paths = {{ {{ {{ {{ x = 10, y = 20 }}, {{ x = 500, y = 200 }} }} }} }},
    is_path_active = function() return true end,
    nodes_to_goal = function() return 40 end,
    nodes_from_start = function() return 60 end,
}}

local hero_ent = {{
    id = 10,
    template_name = "hero_elves_archer",
    pos = {{ x = 300, y = 300 }},
    health = {{ hp = 350, hp_max = 350, dead = false }},
    hero = {{ level = 2, xp = 200, skills = {{ ultimate = {{ level = 1, controller_name = "u" }} }} }},
    nav_rally = {{ pos = {{ x = 300, y = 300 }} }},
}}

local archer_ent = {{
    id = 1,
    template_name = "tower_archer_1",
    pos = {{ x = 200, y = 250 }},
    tower = {{ holder_id = "29", type = "archer", level = 1, spent = 70, can_be_sold = true, range_offset = {{ x = 0, y = 10 }} }},
    attacks = {{ range = 185 }},
}}

game = {{
    item_name = "game",
    store = {{
        level_idx = 1, level_mode = 1, level_difficulty = 2,
        wave_group_number = 1, wave_group_total = 6,
        waves_finished = false, next_wave_group_ready = nil,
        lives = 20, player_gold = 120, player_score = 0,
        tick = 100, tick_ts = 1.67, ts = 1.67, tick_length = 1/60,
        paused = false, game_outcome = nil, locked_towers = {{}},
        entities = {{ [1] = archer_ent, [10] = hero_ent }},
    }},
    game_gui = {{
        pauseview = {{ hidden = true }},
        notiview = {{ hidden = true }},
        heroes = {{ {{ hero_id = 10 }} }},
        entity_by_id = function(self, id) return game.store.entities[id] end,
        list_heroes = function() return {{ hero_ent }} end,
        power_1 = {{ mode = "default", cooldown_time = 60, start_ts = 0, is_disabled = function() return false end }},
        power_2 = {{ mode = "cooldown", cooldown_time = 15, start_ts = 1.0, is_disabled = function() return false end }},
        power_3 = {{ mode = "default", cooldown_time = 40, start_ts = 0, is_disabled = function() return false end }},
        restart_game = function()
            game.store.restart_count = (game.store.restart_count or 0) + 1
            game.store.lives = 20
            game.store.player_gold = 320
            game.store.game_outcome = nil
            custom_script:game_init()
        end,
    }},
}}
director = {{ active_item = game }}

local bridge = assert(dofile("{adapter_path_lua}"))
assert(bridge:init() == true)
local reg_after_init = sig_reg_count
bridge:game_init()
assert(sig_reg_count == reg_after_init, "signal handlers must be registered exactly once")

-- First update emits battle_start and verifies tower attack_range/range_offset + path start/exit
bridge:update(0.016)
local st0 = bridge.dispatch_request({{ id = 1, cmd = "get_state" }})
assert(st0.ok and st0.data.towers[1].attack_range == 185 and st0.data.towers[1].range_offset.y == 10)
assert(st0.data.paths[1].start_pos.x == 10 and st0.data.paths[1].exit_pos.x == 500)

-- 1. Boss multi-life leak via native enemy-reached-goal signal (deducts 5 lives, zero double-count on next update!)
local boss_ent = {{
    id = 500, template_name = "enemy_boss_spider",
    enemy = {{ lives_cost = 5 }},
    health = {{ armor = 0.6, magic_armor = 0.2 }},
    nav_path = {{ pi = 1 }},
    vis = {{ flags = 0 }},
}}
mock_sig.emit("enemy-reached-goal", boss_ent)
game.store.lives = 15 -- exact systems.lua sequence right after emit
bridge:update(0.016)

local ev1 = bridge.dispatch_request({{ id = 2, cmd = "get_events", params = {{ since_seq = 0 }} }})
assert(ev1.ok and #ev1.data.events == 2, "expected battle_start + 1 enemy_leaked, got " .. tostring(#ev1.data.events))
local leak_ev = ev1.data.events[2]
assert(leak_ev.type == "enemy_leaked" and leak_ev.data.lives_cost == 5 and leak_ev.data.lives_after == 15)
assert(leak_ev.data.template_name == "enemy_boss_spider" and leak_ev.data.armor == 0.6)
assert(leak_ev.data.idle_gold == 120 and #leak_ev.data.ready_abilities == 2)

-- 2. Fallback lives drop without signal (e.g. scripted -2 lives)
local cursor = ev1.data.last_seq
game.store.lives = 13
bridge:update(0.016)
local ev2 = bridge.dispatch_request({{ id = 3, cmd = "get_events", params = {{ since_seq = cursor }} }})
assert(#ev2.data.events == 1 and ev2.data.events[1].type == "enemy_leaked" and ev2.data.events[1].data.lives_cost == 2)
cursor = ev2.data.last_seq

-- 3. Configure new auto-pause triggers: gold_threshold=200, hero_low_hp=0.35, hero_died=true
local cfg = bridge.dispatch_request({{ id = 4, cmd = "configure_auto_pause", params = {{
    enabled = true, wave_start = false, new_enemy_type = false, leak_danger = false,
    max_run_seconds = 0, gold_threshold = 200, hero_low_hp = 0.35, hero_died = true,
}} }})
assert(cfg.ok and cfg.data.auto_pause_config.gold_threshold == 200 and cfg.data.auto_pause_config.hero_low_hp == 0.35)

-- 3a. gold_threshold triggers once at 210, does NOT re-trigger while still >= 200, re-arms after dropping < 200!
game.store.player_gold = 210
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "gold_threshold")
bridge.dispatch_request({{ id = 5, cmd = "set_paused", params = {{ paused = false }} }})
bridge:update(0.016)
assert(game.store.paused == false, "gold_threshold must not infinite-loop pause while still >= threshold")
game.store.player_gold = 150
bridge:update(0.016) -- re-arms!
game.store.player_gold = 205
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "gold_threshold")

-- 3b. hero_low_hp triggers once at 30%, does NOT loop at 28%, re-arms after healing to 60%!
bridge.dispatch_request({{ id = 6, cmd = "set_paused", params = {{ paused = false }} }})
hero_ent.health.hp = 105 -- 0.30 <= 0.35
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "hero_low_hp")
bridge.dispatch_request({{ id = 7, cmd = "set_paused", params = {{ paused = false }} }})
hero_ent.health.hp = 98
bridge:update(0.016)
assert(game.store.paused == false, "hero_low_hp must not infinite-loop while still low")
hero_ent.health.hp = 220 -- healed > 0.45 -> re-arms!
bridge:update(0.016)

-- 3c. hero_died triggers auto-pause + logs hero_died event, then revive logs hero_revived!
hero_ent.health.hp = 0
hero_ent.health.dead = true
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "hero_died")
local ev3 = bridge.dispatch_request({{ id = 8, cmd = "get_events", params = {{ since_seq = cursor }} }})
assert(#ev3.data.events == 1 and ev3.data.events[1].type == "hero_died")
cursor = ev3.data.last_seq

bridge.dispatch_request({{ id = 9, cmd = "set_paused", params = {{ paused = false }} }})
hero_ent.health.dead = false
hero_ent.health.hp = 350
bridge:update(0.016)
local ev4 = bridge.dispatch_request({{ id = 10, cmd = "get_events", params = {{ since_seq = cursor }} }})
assert(#ev4.data.events == 1 and ev4.data.events[1].type == "hero_revived")
cursor = ev4.data.last_seq

-- 4. game-victory signal emits structured game_outcome with stars
game.store.game_outcome = {{ victory = true, stars = 3, lives_left = 19, level_idx = 1, level_mode = 1, level_difficulty = 2 }}
mock_sig.emit("game-victory", game.store)
local ev5 = bridge.dispatch_request({{ id = 11, cmd = "get_events", params = {{ since_seq = cursor }} }})
assert(#ev5.data.events == 1 and ev5.data.events[1].type == "game_outcome" and ev5.data.events[1].data.outcome.stars == 3)

-- 5. restart_level clears event_log cleanly
local rr = bridge.dispatch_request({{ id = 12, cmd = "restart_level" }})
assert(rr.ok and rr.data.deferred == true)
bridge:update(0.016) -- executes deferred restart
local ev_post = bridge.dispatch_request({{ id = 13, cmd = "get_events", params = {{ since_seq = 0 }} }})
assert(#ev_post.data.events == 0 and ev_post.data.last_seq == 0, "event_log must clear on restart")

return "PHASE2_LUAJIT_ALL_PASS"
"""
            code_bytes = harness.encode("utf-8")
            rc = lua.luaL_loadbuffer(L, code_bytes, len(code_bytes), b"@test_phase2_harness")
            if rc != 0:
                sz = ctypes.c_size_t()
                err = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
                self.fail(f"LuaJIT load error: {err}")
            rc = lua.lua_pcall(L, 0, 1, 0)
            sz = ctypes.c_size_t()
            out = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
            if rc != 0:
                self.fail(f"LuaJIT runtime test failed: {out}")
            self.assertEqual(out, "PHASE2_LUAJIT_ALL_PASS")
        finally:
            lua.lua_close(L)


class TestPhase2TacticsModules(unittest.TestCase):
    def test_topology_choke_points_rally_candidates_and_lead_clusters(self) -> None:
        state = make_realistic_kr3_state()
        topo = analyze_tower_topology(state["towers"], state["paths"])

        # T35 at (480, 360) sits right between path 1 and path 2 -> multi-path choke point!
        t35 = topo["towers"]["35"]
        self.assertTrue(t35["is_choke_point"])
        self.assertEqual(t35["covered_paths"], [1, 2])
        self.assertGreater(t35["covered_length"], 200.0)
        self.assertIsNotNone(t35["min_dist_to_exit"])
        self.assertTrue(len(t35["rally_candidates"]) >= 1)

        # T37 at (200, 140) is front of path 2 only
        t37 = topo["towers"]["37"]
        self.assertEqual(t37["zone"], "front")
        self.assertEqual(t37["covered_paths"], [2])

        # Enemy clustering: 3 enemies grouped on path 1 + 1 flying on path 2
        clusters = compute_enemy_clusters(state["enemies"], state["paths"], lead_seconds=1.0, cluster_radius=90.0)
        self.assertEqual(len(clusters), 2)
        top = clusters[0]
        self.assertEqual(top["count"], 3)
        self.assertEqual(top["path_indexes"], [1])
        # Lead X must advance forward along path 1 (moving right, so lead_x > current_center_x)
        self.assertGreater(top["lead_pos"]["x"], top["current_center"]["x"])

    def test_topology_deduplicates_overlapping_paths_and_ranks_top_chokes(self) -> None:
        # 1. Six identical/near-identical overlapping logical paths along one straight road:
        #    deduplicated covered_length stays single-road and NO holder is flagged as choke.
        straight_paths = [
            {
                "path_index": pi,
                "active": True,
                "waypoints": [{"x": 0.0, "y": 300.0 + (pi - 3.5) * 2.0}, {"x": 1400.0, "y": 300.0 + (pi - 3.5) * 2.0}],
            }
            for pi in range(1, 7)
        ]
        straight_towers = [
            {"id": i, "holder_id": str(i), "pos": {"x": 140.0 + i * 110.0, "y": 340.0}, "range_offset": {"x": 0, "y": 0}}
            for i in range(1, 11)
        ]
        straight_topo = analyze_tower_topology(straight_towers, straight_paths)
        self.assertEqual(straight_topo["choke_holders"], [])
        for td in straight_topo["towers"].values():
            self.assertFalse(td["is_choke_point"])
            self.assertEqual(td["junction_cells"], 0)
            self.assertEqual(td["road_components"], 1)
            # Single-road coverage across 160px range is ~320px, NOT 6x (~1920px)
            self.assertLess(td["covered_length"], 420.0)

        # 2. Stage-2-like mixed map: 6 logical paths share outer roads and fork/merge around a central loop.
        mixed_paths = [
            {"path_index": 1, "active": True, "waypoints": [{"x": 0, "y": 350}, {"x": 450, "y": 350}, {"x": 650, "y": 460}, {"x": 850, "y": 350}, {"x": 1400, "y": 350}]},
            {"path_index": 2, "active": True, "waypoints": [{"x": 0, "y": 352}, {"x": 450, "y": 352}, {"x": 650, "y": 240}, {"x": 850, "y": 352}, {"x": 1400, "y": 352}]},
            {"path_index": 3, "active": True, "waypoints": [{"x": 0, "y": 348}, {"x": 450, "y": 348}, {"x": 650, "y": 458}, {"x": 850, "y": 348}, {"x": 1400, "y": 348}]},
            {"path_index": 4, "active": True, "waypoints": [{"x": 0, "y": 351}, {"x": 450, "y": 351}, {"x": 650, "y": 242}, {"x": 850, "y": 351}, {"x": 1400, "y": 351}]},
            {"path_index": 5, "active": True, "waypoints": [{"x": 0, "y": 349}, {"x": 450, "y": 349}, {"x": 650, "y": 462}, {"x": 850, "y": 349}, {"x": 1400, "y": 349}]},
            {"path_index": 6, "active": True, "waypoints": [{"x": 0, "y": 353}, {"x": 450, "y": 353}, {"x": 650, "y": 238}, {"x": 850, "y": 353}, {"x": 1400, "y": 353}]},
        ]
        mixed_towers = [
            {"id": 1, "holder_id": "outer_l1", "pos": {"x": 100, "y": 395}, "range_offset": {"x": 0, "y": 0}},
            {"id": 2, "holder_id": "outer_l2", "pos": {"x": 200, "y": 395}, "range_offset": {"x": 0, "y": 0}},
            {"id": 3, "holder_id": "outer_l3", "pos": {"x": 250, "y": 305}, "range_offset": {"x": 0, "y": 0}},
            {"id": 4, "holder_id": "fork_left", "pos": {"x": 455, "y": 350}, "range_offset": {"x": 0, "y": 0}},
            {"id": 5, "holder_id": "loop_mid", "pos": {"x": 650, "y": 350}, "range_offset": {"x": 0, "y": 0}},
            {"id": 6, "holder_id": "merge_right", "pos": {"x": 845, "y": 350}, "range_offset": {"x": 0, "y": 0}},
            {"id": 7, "holder_id": "outer_r1", "pos": {"x": 1050, "y": 305}, "range_offset": {"x": 0, "y": 0}},
            {"id": 8, "holder_id": "outer_r2", "pos": {"x": 1150, "y": 395}, "range_offset": {"x": 0, "y": 0}},
            {"id": 9, "holder_id": "outer_r3", "pos": {"x": 1250, "y": 395}, "range_offset": {"x": 0, "y": 0}},
            {"id": 10, "holder_id": "outer_r4", "pos": {"x": 1350, "y": 305}, "range_offset": {"x": 0, "y": 0}},
        ]
        mixed_topo = analyze_tower_topology(mixed_towers, mixed_paths)
        chokes = mixed_topo["choke_holders"]
        self.assertGreaterEqual(len(chokes), 1)
        self.assertLessEqual(len(chokes), 3)
        self.assertTrue(set(chokes).issubset({"fork_left", "loop_mid", "merge_right"}))
        for outer in ("outer_l1", "outer_l2", "outer_l3", "outer_r1", "outer_r2", "outer_r3", "outer_r4"):
            self.assertFalse(mixed_topo["towers"][outer]["is_choke_point"])
        # Verify choke_holders are sorted by descending choke_score
        choke_scores = [mixed_topo["towers"][hk]["choke_score"] for hk in chokes]
        self.assertEqual(choke_scores, sorted(choke_scores, reverse=True))

    def test_blackbox_attribution_and_dimension_isolated_notes(self) -> None:
        state = make_realistic_kr3_state()
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / "runs"
            notes_dir = Path(td) / "notes"

            # Attempt 1: Defeat with Boss multi-life leak + flying leak + idle gold + unused abilities + hero died
            rec1 = BlackboxRecorder(data_dir=runs_dir)
            rec1.record_state(state)
            rec1.record_action("build_tower", {"holder_id": "29", "template": "tower_build_barrack"}, ok=True)
            rec1.record_events(
                [
                    {
                        "seq": 1, "type": "enemy_leaked", "wave": 3, "tick": 2410,
                        "data": {
                            "template_name": "enemy_perython", "path_index": 2, "lives_cost": 1,
                            "armor": 0.0, "magic_armor": 0.0, "flying": True,
                            "idle_gold": 215, "ready_abilities": ["power_1", "power_3"],
                        },
                    },
                    {
                        "seq": 2, "type": "hero_died", "wave": 5, "tick": 5000,
                        "data": {"hero_id": 10, "template_name": "hero_elves_archer"},
                    },
                    {
                        "seq": 3, "type": "enemy_leaked", "wave": 6, "tick": 6500,
                        "data": {
                            "template_name": "enemy_boss_armored", "path_index": 1, "lives_cost": 19,
                            "armor": 0.7, "magic_armor": 0.0, "flying": False,
                            "idle_gold": 140, "ready_abilities": [],
                        },
                    },
                    {
                        "seq": 4, "type": "game_outcome", "wave": 6, "tick": 6501,
                        "data": {"result": "defeat", "outcome": {"victory": False, "stars": 0, "lives_left": 0}},
                    },
                ]
            )
            saved_run = rec1.save()
            self.assertTrue(saved_run.is_file())
            self.assertEqual(saved_run.parent, runs_dir)

            analysis1 = rec1.analyze()
            self.assertEqual(analysis1["outcome"], "defeat")
            self.assertEqual(analysis1["total_lives_lost"], 20)
            for tag in (
                "FLYING_LEAK",
                "HIGH_ARMOR_LEAK",
                "BOSS_MULTI_LIFE_LEAK",
                "IDLE_GOLD_AT_LEAK",
                "UNUSED_ABILITIES_AT_LEAK",
                "HERO_DIED_DURING_BATTLE",
            ):
                self.assertIn(tag, analysis1["root_causes"])

            note1, note_path = update_note_from_analysis(
                analysis1,
                adjustments=["Add archer on T33 for path 2 flying", "Build mage on T35 choke for armored boss"],
                data_dir=notes_dir,
            )
            self.assertEqual(note_path, note_path_for("kr3", 1, 1, 2, data_dir=notes_dir))
            self.assertEqual(note1["attempts_count"], 1)
            self.assertEqual(note1["best_stars"], 0)
            self.assertEqual(len(note1["leak_facts"]), 2)

            # Dimension isolation check: Heroic mode (mode=2) or Hard diff (diff=3) MUST be clean separate files!
            other_mode = load_note("kr3", 1, 2, 2, data_dir=notes_dir)
            other_diff = load_note("kr3", 1, 1, 3, data_dir=notes_dir)
            self.assertEqual(other_mode["attempts_count"], 0)
            self.assertEqual(other_diff["attempts_count"], 0)

            # Attempt 2: 3-star victory merges cleanly into the same (kr3, 1, 1, 2) note
            rec2 = BlackboxRecorder(game_id="kr3", level_idx=1, level_mode=1, level_difficulty=2, data_dir=runs_dir)
            rec2.record_events(
                [
                    {
                        "seq": 1, "type": "game_outcome", "wave": 6, "tick": 7000,
                        "data": {"result": "victory", "outcome": {"victory": True, "stars": 3, "lives_left": 20}},
                    }
                ]
            )
            note2, _ = update_note_from_analysis(rec2.analyze(), adjustments=["3-star clear"], data_dir=notes_dir)
            self.assertEqual(note2["attempts_count"], 2)
            self.assertEqual(note2["best_stars"], 3)

            # Advisor summarizes live state + topology + stage notes compactly
            digest = summarize_state(state, stage_note=note2)
            self.assertEqual(digest["enemy_count"], 4)
            self.assertIn("T35", digest["choke_slots"])
            self.assertEqual(digest["stage_notes"]["best_stars"], 3)
            self.assertEqual(len(digest["strike_targets"]), 2)

    def test_visualizer_renders_compact_png_under_1024px(self) -> None:
        state = make_realistic_kr3_state()
        with tempfile.TemporaryDirectory() as td:
            out_png = Path(td) / "tactical_test.png"
            meta = render_tactical_map(state, out_png, max_side=1024)
            self.assertTrue(out_png.is_file())
            self.assertLessEqual(meta["width"], 1024)
            self.assertLessEqual(meta["height"], 1024)
            self.assertGreater(meta["bytes"], 2000)
            with Image.open(out_png) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(im.size, (meta["width"], meta["height"]))
                # Verify image is not blank/monochrome
                extrema = im.getextrema()
                self.assertTrue(any(lo < hi for lo, hi in extrema))


if __name__ == "__main__":
    unittest.main(verbosity=2)
