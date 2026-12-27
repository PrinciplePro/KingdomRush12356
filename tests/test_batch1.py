"""Comprehensive offline verification suite for Batch 1 (KR1/KR2/KR3 real lua51.dll + Python tactics/MCP).

Covers:
1. Human-fair skull-flag `next_wave` preview (seen/unseen "?" mask, Iron mode count mask, Wave 0 0-gold, countdown).
2. Enemy control/status/immunity fields + NO double-slow on `effective_speed` + 0-lead on blocked/stunned enemies.
3. Barrack aggregated `soldiers` telemetry + `can_rally` fix (KR1 sorcerer, KR2 mecha/necromancer/frankenstein,
   KR3 druid, mercenary camps).
4. Tower `refund_gold` (Wave 0 full vs mid-wave factor) + unaffordable `upgrade_analysis` multi-tier range coverage.
5. Two-tier `leak_danger` (warning -> critical + ETA + teleport re-arm) + edge-triggered `life_lost`,
   `next_wave_ready`, `path_activated`, `build_complete` + full reset on `restart_level`.
6. Per-`game_id` `--data-dir` isolation (`kr1/` vs `kr3/`), blackbox `towers_at_leak`, notes `observed_waves`,
   and visualizer co-located `S2/S3/S5/S6` spawn merging + `P#` labels + incoming wave highlight.

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_batch1.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_bridge.server import create_server
from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import load_note, update_note_from_analysis
from tactics.topology import (
    _build_sampled_paths,
    analyze_tower_upgrade_ranges,
    compute_enemy_clusters,
    project_enemy_lead_pos,
)
from tactics.visualizer import render_tactical_map
from tests.test_kr1_kr2 import (
    COMMON_DIR,
    KR1_ADAPTER,
    KR1_EXE,
    KR1_LUA_DLL,
    KR2_ADAPTER,
    KR2_EXE,
    KR2_LUA_DLL,
    _run_luajit_script,
)
from tests.test_phase3 import _MockBridgeServer

KR3_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush Origins")
KR3_LUA_DLL = KR3_DIR / "lua51.dll"
KR3_EXE = KR3_DIR / "Kingdom Rush Origins.exe"
KR3_ADAPTER = REPO_ROOT / "adapters" / "kr3" / "kr_ai_bridge.lua"


def _make_straight_paths() -> list[dict[str, Any]]:
    return [
        {
            "path_index": 1,
            "active": True,
            "waypoints": [
                {"x": 0.0, "y": 400.0},
                {"x": 200.0, "y": 400.0},
                {"x": 400.0, "y": 400.0},
                {"x": 600.0, "y": 400.0},
            ],
        },
        {
            "path_index": 2,
            "active": True,
            "waypoints": [
                {"x": 0.0, "y": 240.0},
                {"x": 200.0, "y": 240.0},
                {"x": 400.0, "y": 240.0},
                {"x": 600.0, "y": 240.0},
            ],
        },
    ]


class TestBatch1RealLuaJIT(unittest.TestCase):
    """Run real KR1/KR2/KR3 LuaJIT 2.0.4 VM tests against bridge_core.lua."""

    def test_kr3_skull_flag_enemy_status_refund_and_autopause_in_real_luajit(self) -> None:
        if not (KR3_LUA_DLL.is_file() and KR3_EXE.is_file()):
            self.skipTest("KR3 Steam binaries not found locally")

        lua_script = f"""
package.path = "{KR3_ADAPTER.parent.as_posix()}/?.lua;{COMMON_DIR.as_posix()}/?.lua;" .. package.path
package.preload["json"] = function() return _REAL_JSON end
package.preload["lib.json"] = function() return _REAL_JSON end
package.preload["socket"] = function()
    return {{
        tcp = function()
            return {{
                setoption = function() return 1 end,
                settimeout = function() return 1 end,
                bind = function() return 1 end,
                listen = function() return 1 end,
                accept = function() return nil, "timeout" end,
                close = function() end,
            }}
        end
    }}
end

FPS = 30
F_BLOCK = 1
F_RANGED = 2
F_MOD = 4
F_AREA = 8
F_HERO = 16
F_BOSS = 32
F_MINIBOSS = 64
F_FLYING = 128
F_POISON = 2048
F_POLYMORPH = 8192
F_STUN = 16384
F_TELEPORT = 32768
F_FREEZE = 131072
F_INSTAKILL = 524288
DAMAGE_PHYSICAL = 1
DAMAGE_MAGICAL = 2
DAMAGE_TRUE = 4
DAMAGE_EXPLOSION = 8
DAMAGE_INSTAKILL = 256
DAMAGE_POISON = 512
GAME_MODE_CAMPAIGN = 1
GAME_MODE_IRON = 3
GAME_MODE_ENDLESS = 4
TERRAIN_LAND = 1

local sig_handlers = {{}}
package.preload["hump.signal"] = function()
    return {{
        register = function(name, fn)
            sig_handlers[name] = sig_handlers[name] or {{}}
            table.insert(sig_handlers[name], fn)
        end,
        emit = function(name, ...)
            for _, fn in ipairs(sig_handlers[name] or {{}}) do fn(...) end
        end
    }}
end

package.preload["storage"] = function()
    return {{ active_slot_idx = 3 }}
end
package.preload["game_settings"] = function()
    return {{ early_wave_reward_per_second = 1 }}
end

local path_active = {{ [1] = true, [2] = false }}
local path_nodes = {{
    [1] = {{ [1] = {{}}, }},
    [2] = {{ [1] = {{}}, }},
}}
for i = 1, 50 do
    path_nodes[1][1][i] = {{ x = i * 10, y = 400 }}
    path_nodes[2][1][i] = {{ x = i * 10, y = 240 }}
end
package.preload["path_db"] = function()
    return {{
        paths = path_nodes,
        is_path_active = function(_, pi) return path_active[pi] == true end,
        nodes_to_goal = function(_, np) return math.max(0, 50 - (np.ni or 1)) end,
        nodes_from_start = function(_, np) return math.max(0, (np.ni or 1) - 1) end,
        valid_node_nearby = function() return true end,
    }}
end
package.preload["grid_db"] = function()
    return {{ cell_is_only = function() return true end }}
end

local templates = {{
    tower_build_archer = {{ build_name = "tower_archer_1", tower = {{ price = 70 }} }},
    tower_archer_1 = {{ tower = {{ price = 70 }}, attacks = {{ range = 160 }} }},
    tower_archer_2 = {{ tower = {{ price = 110 }}, attacks = {{ range = 200 }} }},
    tower_barrack_1 = {{ tower = {{ price = 100 }}, barrack = {{ rally_range = 140 }} }},
    enemy_gnoll_reaver = {{ vis = {{ flags = 1 }} }},
    enemy_secret_flyer = {{ vis = {{ flags = F_FLYING }} }},
    enemy_secret_ground = {{ vis = {{ flags = 1 }} }},
}}
package.preload["entity_db"] = function()
    return {{ get_template = function(_, name) return templates[name] end }}
end
package.preload["data.tower_menus_data"] = function()
    return {{
        holder = {{ [0] = {{ {{ action = "tw_upgrade", action_arg = "tower_build_archer", place = 1 }} }} }},
        archer = {{ [1] = {{ {{ action = "tw_upgrade", action_arg = "tower_archer_2", place = 5 }}, {{ action = "tw_sell", place = 9 }} }} }},
        barrack = {{ [1] = {{ {{ action = "tw_rally", place = 1 }} }} }},
        druid = {{ [4] = {{ {{ action = "tw_rally", place = 1 }}, {{ action = "upgrade_power", action_arg = "nature", place = 2 }} }} }},
    }}
end

local store = {{
    level_idx = 1,
    level_mode = GAME_MODE_CAMPAIGN,
    level_difficulty = 2,
    wave_group_number = 0,
    wave_group_total = 6,
    waves_finished = false,
    next_wave_group_ready = {{
        group_idx = 1,
        interval = 300,
        waves = {{
            {{
                path_index = 1,
                spawns = {{
                    {{ creep = "enemy_gnoll_reaver", creep_aux = "enemy_secret_ground", max = 6, max_same = 2 }},
                    {{ creep = "enemy_secret_flyer", max = 2 }},
                }}
            }},
            {{
                path_index = 2, -- inactive path: must be excluded
                spawns = {{ {{ creep = "enemy_gnoll_reaver", max = 99 }} }}
            }}
        }}
    }},
    seen = {{ enemy_gnoll_reaver = true }},
    lives = 20,
    player_gold = 200,
    player_score = 0,
    tick = 10,
    tick_ts = 10.0,
    last_wave_ts = 0.0,
    tick_length = 1/30,
    paused = true,
    entities = {{}},
}}

-- Build entities: empty holder, archer_1, barrack_1 (2 alive, 1 dead), druid (nature lvl 0),
-- enemies: normal, slowed (max_speed already halved to 30), blocked, stunned, boss+ranged+stealth+immune
store.entities[1] = {{
    id = 1, template_name = "tower_holder", pos = {{ x = 100, y = 360 }},
    tower = {{ type = "holder", level = 0, holder_id = "1", spent = 0, can_be_sold = false }},
    tower_holder = {{ blocked = false }},
}}
store.entities[2] = {{
    id = 2, template_name = "tower_archer_1", pos = {{ x = 200, y = 360 }},
    tower = {{ type = "archer", level = 1, holder_id = "2", spent = 100, refund_factor = 0.6, can_be_sold = true }},
    attacks = {{ range = 160 }},
}}
store.entities[3] = {{
    id = 3, template_name = "tower_barrack_1", pos = {{ x = 300, y = 360 }},
    tower = {{ type = "barrack", level = 1, holder_id = "3", spent = 100, refund_factor = 0.6, can_be_sold = true }},
    barrack = {{
        max_soldiers = 3, rally_range = 140, rally_pos = {{ x = 300, y = 400 }}, rally_terrains = TERRAIN_LAND,
        soldiers = {{
            {{ id = 701, health = {{ hp = 80, hp_max = 100, dead = false }} }},
            {{ id = 702, health = {{ hp = 25, hp_max = 100, dead = false }} }},
            {{ id = 703, health = {{ hp = 0, hp_max = 100, dead = true, death_ts = 5.0, dead_lifetime = 12.0 }} }},
        }},
    }},
}}
store.entities[701] = store.entities[3].barrack.soldiers[1]
store.entities[702] = store.entities[3].barrack.soldiers[2]
store.entities[703] = store.entities[3].barrack.soldiers[3]

store.entities[4] = {{
    id = 4, template_name = "tower_druid", pos = {{ x = 400, y = 360 }},
    tower = {{ type = "druid", level = 4, holder_id = "4", spent = 500, refund_factor = 0.6, can_be_sold = true }},
    barrack = {{ max_soldiers = 0, rally_range = 140, rally_pos = {{ x = 400, y = 400 }}, soldiers = {{}} }},
    powers = {{ nature = {{ level = 0, max_level = 2, price_base = 250, price_inc = 250 }} }},
}}

-- Enemies
store.entities[901] = {{
    id = 901, template_name = "enemy_gnoll_reaver", pos = {{ x = 100, y = 400 }},
    enemy = {{ lives_cost = 1, blockers = {{}} }},
    health = {{ hp = 100, hp_max = 100, armor = 0, magic_armor = 0, dead = false }},
    motion = {{ max_speed = 50 }},
    vis = {{ flags = 1, bans = 0 }},
    nav_path = {{ pi = 1, spi = 1, ni = 10 }}, -- nodes_to_goal = 40
}}
store.entities[902] = {{
    id = 902, template_name = "enemy_slowed", pos = {{ x = 120, y = 400 }},
    enemy = {{ lives_cost = 1, blockers = {{}} }},
    health = {{ hp = 100, hp_max = 100, armor = 0, magic_armor = 0, dead = false }},
    motion = {{ max_speed = 30 }}, -- already halved by mod_slow!
    vis = {{ flags = 1, bans = 0 }},
    nav_path = {{ pi = 1, spi = 1, ni = 12 }}, -- nodes_to_goal = 38
}}
store.entities[999] = {{
    id = 999, template_name = "mod_slow_test",
    modifier = {{ target_id = 902 }},
    slow = {{ factor = 0.5 }},
}}
store.entities[903] = {{
    id = 903, template_name = "enemy_blocked", pos = {{ x = 140, y = 400 }},
    enemy = {{ lives_cost = 1, blockers = {{ 701 }} }},
    health = {{ hp = 100, hp_max = 100, armor = 0, magic_armor = 0, dead = false }},
    motion = {{ max_speed = 60 }},
    vis = {{ flags = 1, bans = 0 }},
    nav_path = {{ pi = 1, spi = 1, ni = 14 }},
}}
store.entities[904] = {{
    id = 904, template_name = "enemy_stunned", pos = {{ x = 160, y = 400 }},
    enemy = {{ lives_cost = 1, blockers = {{}} }},
    unit = {{ is_stunned = true, stun_count = 1 }},
    health = {{ hp = 100, hp_max = 100, armor = 0, magic_armor = 0, dead = false }},
    motion = {{ max_speed = 60 }},
    vis = {{ flags = 1, bans = 0 }},
    nav_path = {{ pi = 1, spi = 1, ni = 16 }},
}}
store.entities[905] = {{
    id = 905, template_name = "enemy_boss_stealth", pos = {{ x = 180, y = 400 }},
    enemy = {{ lives_cost = 5, blockers = {{}} }},
    health = {{ hp = 2000, hp_max = 2000, armor = 0.5, magic_armor = 0.5, dead = false, immune_to = DAMAGE_INSTAKILL }},
    motion = {{ max_speed = 25 }},
    vis = {{ flags = F_BOSS, bans = F_RANGED + F_POISON + F_STUN }},
    ranged = {{ attacks = {{ {{ range = 120 }} }} }},
    nav_path = {{ pi = 1, spi = 1, ni = 18 }},
}}

local game_obj = {{
    store = store,
    simulation = {{
        do_tick = function()
            store:update(1 / 30)
        end,
    }},
    game_gui = {{
        restart_game = function()
            store.wave_group_number = 0
            store.lives = 20
            store.tick = 1
            store.tick_ts = 0.03
            store.paused = true
        end,
    }},
}}
function store:update(dt)
    self.tick = self.tick + 1
    self.tick_ts = self.tick_ts + dt
    -- process pending build_tower upgrade_to -> build_animation
    for id, e in pairs(self.entities) do
        if type(e) == "table" and type(e.tower) == "table" and e.tower.upgrade_to == "tower_build_archer" then
            self.player_gold = self.player_gold - 70
            self.entities[id] = nil
            self.entities[11] = {{
                id = 11, template_name = "tower_build_archer", build_name = "tower_archer_1",
                pos = e.pos,
                tower = {{ type = "build_animation", level = 0, holder_id = e.tower.holder_id, spent = 70 }},
            }}
            break
        end
    end
end

director = {{ active_item = game_obj, item_name = "game" }}
game = game_obj

local bridge = require("kr_ai_bridge")
bridge:init()

local function call(cmd, params)
    local r = bridge.dispatch_request({{ id = 1, cmd = cmd, params = params }})
    return r
end

local out = {{}}

-- 1. Wave 0 get_state: skull flag preview, refund_gold=100, soldiers, druid can_rally=false, enemy statuses
local s0 = call("get_state", {{ allow_wave_peek = false }})
out.wave0_next_wave = s0.data.battle.next_wave
out.wave0_waves_peek = s0.data.waves_peek
out.towers_w0 = s0.data.towers
out.enemies_w0 = s0.data.enemies

-- Test druid rally rejected before nature power
out.druid_rally_before = call("set_rally_point", {{ holder_id = "4", x = 400, y = 400 }})
-- Upgrade druid nature to level 2 -> can_rally=true, total=2
store.entities[4].powers.nature.level = 2
local s_druid2 = call("get_state", {{}})
for _, t in ipairs(s_druid2.data.towers) do
    if tostring(t.holder_id) == "4" then out.druid_after = t end
end

-- 2. Wave 1 + Wave 2 ready: countdown & early_call_gold + mid-wave refund_gold=60
store.wave_group_number = 1
store.last_wave_ts = 10.0
store.tick_ts = 16.0
store.next_wave_group_ready = {{
    group_idx = 2,
    interval = 300, -- 10s at 30 FPS -> 4s remaining -> 4 gold
    waves = {{ {{ path_index = 1, spawns = {{ {{ creep = "enemy_gnoll_reaver", max = 5 }} }} }} }},
}}
local s1 = call("get_state", {{}})
out.wave2_preview = s1.data.battle.next_wave
for _, t in ipairs(s1.data.towers) do
    if tostring(t.holder_id) == "2" then out.archer_w1 = t end
end

-- 3. Iron mode hides enemy counts in next_wave preview
store.level_mode = GAME_MODE_IRON
local s_iron = call("get_state", {{}})
out.iron_preview = s_iron.data.battle.next_wave
store.level_mode = GAME_MODE_CAMPAIGN

-- 4. Auto-pause suite: next_wave_ready (Wave 0 no misfire, Wave 2 once, no loop), two-tier leak_danger,
--    life_lost (Boss 5 lives), path_activated, build_complete, restart_level reset!
-- Reset to Wave 0 with group_idx=1 first to prove Wave 0 never misfires next_wave_ready
store.wave_group_number = 0
store.next_wave_group_ready = {{ group_idx = 1, interval = 300, waves = {{}} }}
store.tick_ts = 16.0
bridge.reset_tracker("test_init")
call("configure_auto_pause", {{
    enabled = true,
    wave_start = false,
    new_enemy_type = false,
    leak_danger = true,
    leak_danger_nodes = 30,
    leak_critical_nodes = 10,
    leak_critical_eta = 0,
    life_lost = true,
    next_wave_ready = true,
    path_activated = true,
    build_complete = true,
    max_run_seconds = 0,
    clear_last = true,
}})
store.paused = false
bridge:update(0.03)
out.wave0_ready_paused = store.paused

-- Wave 2 becomes ready -> triggers next_wave_ready ONCE
store.wave_group_number = 1
store.next_wave_group_ready = {{
    group_idx = 2, interval = 300,
    waves = {{ {{ path_index = 1, spawns = {{ {{ creep = "enemy_gnoll_reaver", max = 3 }} }} }} }},
}}
bridge:update(0.03)
out.nwr_first = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}
-- Unpause without calling wave -> MUST NOT re-pause on same wave 2
store.paused = false
bridge.tracker.last_auto_pause = nil
bridge:update(0.03)
out.nwr_second_paused = store.paused

-- Two-tier leak_danger: enemy 901 moves to ni=26 (nodes_to_goal=24 <= 30 warning)
store.entities[901].nav_path.ni = 26
bridge:update(0.03)
out.leak_warn = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}
-- Unpause at ni=32 (nodes_to_goal=18, still tier 1) -> MUST NOT re-pause
store.paused = false
bridge.tracker.last_auto_pause = nil
store.entities[901].nav_path.ni = 32
bridge:update(0.03)
out.leak_warn_repeat_paused = store.paused
-- Advance to ni=42 (nodes_to_goal=8 <= 10 critical) -> MUST pause a SECOND time at critical tier!
store.entities[901].nav_path.ni = 42
bridge:update(0.03)
out.leak_crit = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}
-- Unpause at ni=45 (nodes_to_goal=5, still tier 2) -> MUST NOT re-pause
store.paused = false
bridge.tracker.last_auto_pause = nil
store.entities[901].nav_path.ni = 45
bridge:update(0.03)
out.leak_crit_repeat_paused = store.paused
-- Teleport enemy 901 back to ni=5 (nodes_to_goal=45 > 35) -> re-arms!
store.entities[901].nav_path.ni = 5
bridge:update(0.03)
store.entities[901].nav_path.ni = 25 -- nodes_to_goal=25 <= 30
bridge:update(0.03)
out.leak_rearmed = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}

-- ETA-based critical escalation on enemy 902 (nodes_to_goal=20 > 10, dist=200px, speed=100 -> ETA=2.0 <= 2.5)
store.paused = false
bridge.tracker.last_auto_pause = nil
store.entities[901].nav_path.ni = 5
store.entities[902].motion.max_speed = 100
store.entities[902].nav_path.ni = 30 -- nodes_to_goal=20, dist=200px -> ETA=2.0s
call("configure_auto_pause", {{ leak_critical_eta = 2.5, clear_last = true }})
bridge:update(0.03)
out.leak_eta_crit = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}
call("configure_auto_pause", {{ leak_critical_eta = 0, leak_danger = false, clear_last = true }})

-- path_activated: path 2 flips false -> true
store.paused = false
path_active[2] = true
bridge:update(0.03)
out.path_act = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}
store.paused = false
bridge.tracker.last_auto_pause = nil
bridge:update(0.03)
out.path_act_repeat_paused = store.paused

-- build_complete: build_tower on holder 1 -> build_animation -> tower_archer_1
store.paused = true
call("build_tower", {{ holder_id = "1", template = "tower_build_archer" }})
store.paused = false
bridge.tracker.last_auto_pause = nil
-- Complete construction
store.entities[11] = nil
store.entities[12] = {{
    id = 12, template_name = "tower_archer_1", pos = {{ x = 100, y = 360 }},
    tower = {{ type = "archer", level = 1, holder_id = "1", spent = 70, refund_factor = 0.6, can_be_sold = true }},
    attacks = {{ range = 160 }},
}}
bridge:update(0.03)
out.build_done = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}

-- life_lost: boss leaks 5 lives (20 -> 15)
store.paused = false
bridge.tracker.last_auto_pause = nil
local sig = require("hump.signal")
sig.emit("enemy-reached-goal", store.entities[905])
store.lives = 15
bridge:update(0.03)
out.life_lost = {{ paused = store.paused, last = bridge.tracker.last_auto_pause }}

-- restart_level resets trackers cleanly
call("restart_level", {{}})
bridge:update(0.03)
out.after_restart_leak_tiers = (next(bridge.tracker.leak_alert_tier) == nil)
out.after_restart_last_wave_ready = bridge.tracker.last_wave_ready_idx

return _REAL_JSON.encode(out)
"""
        raw = _run_luajit_script(KR3_LUA_DLL, KR3_EXE, lua_script)
        data = json.loads(raw)

        # 1. Skull-flag human-fair preview checks
        nw0 = data["wave0_next_wave"]
        self.assertTrue(nw0["ready"])
        self.assertEqual(nw0["wave_number"], 1)
        self.assertEqual(nw0["paths"], [1])  # inactive path 2 excluded
        self.assertTrue(nw0["has_flying"])
        self.assertIsNone(nw0.get("countdown_sec"))
        self.assertEqual(nw0["early_call_gold"], 0)
        # Seen enemy named (4 out of alternating 6: 2 reaver, 2 ground, 2 reaver -> 4 reaver + 2 ground + 2 flyer = 4 unknown!)
        by_name = {e["template"]: e.get("count") for e in nw0["enemies"]}
        self.assertEqual(by_name, {"enemy_gnoll_reaver": 4, "?": 4})
        self.assertNotIn("enemy_secret_flyer", json.dumps(nw0))
        self.assertNotIn("enemy_secret_ground", json.dumps(nw0))
        self.assertIsNone(data.get("wave0_waves_peek"))

        # Wave 2 ready countdown + early call bounty
        nw2 = data["wave2_preview"]
        self.assertEqual(nw2["wave_number"], 2)
        self.assertEqual(nw2["countdown_sec"], 4.0)
        self.assertEqual(nw2["early_call_gold"], 4)

        # Iron mode omits counts
        iron_nw = data["iron_preview"]
        for item in iron_nw["enemies"]:
            self.assertNotIn("count", item)

        # 2. Refund gold (Wave 0 full vs Wave 1 60%) & upgrade range metadata
        towers_w0 = {str(t["holder_id"]): t for t in data["towers_w0"]}
        self.assertEqual(towers_w0["2"]["refund_gold"], 100)
        self.assertEqual(data["archer_w1"]["refund_gold"], 60)
        self.assertEqual(towers_w0["1"]["build_options"][0]["range"], 160)
        self.assertEqual(towers_w0["2"]["upgrade_options"][0]["range"], 200)

        # 3. Barrack soldiers summary & druid can_rally fix
        barrack = towers_w0["3"]
        self.assertTrue(barrack["can_rally"])
        self.assertEqual(barrack["soldiers"]["alive"], 2)
        self.assertEqual(barrack["soldiers"]["total"], 3)
        self.assertAlmostEqual(barrack["soldiers"]["min_hp_ratio"], 0.25, places=2)
        self.assertAlmostEqual(barrack["soldiers"]["next_respawn_sec"], 7.0, places=2)

        druid_before = towers_w0["4"]
        self.assertFalse(druid_before["can_rally"])
        self.assertIsNone(druid_before.get("soldiers"))
        self.assertFalse(data["druid_rally_before"]["ok"])
        self.assertEqual(data["druid_rally_before"]["error"]["code"], "RALLY_UNAVAILABLE")
        self.assertTrue(data["druid_after"]["can_rally"])
        self.assertEqual(data["druid_after"]["soldiers"]["total"], 2)

        # 4. Enemy control/status/immunities & NO double-slow
        enemies_w0 = {int(e["id"]): e for e in data["enemies_w0"]}
        e_norm = enemies_w0[901]
        self.assertEqual(e_norm["effective_speed"], 50)
        for sparse_key in ("blocked", "stunned", "slow_factor", "is_boss", "is_miniboss", "ranged", "stealth", "immune_to"):
            self.assertNotIn(sparse_key, e_norm)

        e_slow = enemies_w0[902]
        self.assertEqual(e_slow["speed"], 30)
        self.assertEqual(e_slow["effective_speed"], 30)  # NOT 15 (no double-slow!)
        self.assertAlmostEqual(e_slow["slow_factor"], 0.5, places=2)

        e_blk = enemies_w0[903]
        self.assertTrue(e_blk["blocked"])
        self.assertEqual(e_blk["effective_speed"], 0)

        e_stn = enemies_w0[904]
        self.assertTrue(e_stn["stunned"])
        self.assertEqual(e_stn["effective_speed"], 0)

        e_boss = enemies_w0[905]
        self.assertTrue(e_boss["is_boss"])
        self.assertTrue(e_boss["ranged"])
        self.assertTrue(e_boss["stealth"])
        self.assertCountEqual(e_boss["immune_to"], ["instakill", "poison", "stun"])

        # 5. Auto-pause edge triggers & two-tier leak_danger
        self.assertFalse(data["wave0_ready_paused"])
        self.assertTrue(data["nwr_first"]["paused"])
        self.assertEqual(data["nwr_first"]["last"]["reason"], "next_wave_ready")
        self.assertEqual(data["nwr_first"]["last"]["detail"]["wave_number"], 2)
        self.assertFalse(data["nwr_second_paused"])

        self.assertTrue(data["leak_warn"]["paused"])
        self.assertEqual(data["leak_warn"]["last"]["reason"], "leak_danger")
        self.assertEqual(data["leak_warn"]["last"]["detail"]["tier"], "warning")
        self.assertFalse(data["leak_warn_repeat_paused"])

        self.assertTrue(data["leak_crit"]["paused"])
        self.assertEqual(data["leak_crit"]["last"]["reason"], "leak_danger")
        self.assertEqual(data["leak_crit"]["last"]["detail"]["tier"], "critical")
        self.assertFalse(data["leak_crit_repeat_paused"])

        self.assertTrue(data["leak_rearmed"]["paused"])
        self.assertEqual(data["leak_rearmed"]["last"]["detail"]["tier"], "warning")

        self.assertTrue(data["leak_eta_crit"]["paused"])
        self.assertEqual(data["leak_eta_crit"]["last"]["detail"]["tier"], "critical")
        self.assertAlmostEqual(data["leak_eta_crit"]["last"]["detail"]["eta_sec"], 2.0, places=2)

        self.assertTrue(data["path_act"]["paused"])
        self.assertEqual(data["path_act"]["last"]["reason"], "path_activated")
        self.assertEqual(data["path_act"]["last"]["detail"]["path_index"], 2)
        self.assertTrue(data["path_act"]["last"]["detail"]["recompute_topology"])
        self.assertFalse(data["path_act_repeat_paused"])

        self.assertTrue(data["build_done"]["paused"])
        self.assertEqual(data["build_done"]["last"]["reason"], "build_complete")
        self.assertEqual(data["build_done"]["last"]["detail"]["template_name"], "tower_archer_1")

        self.assertTrue(data["life_lost"]["paused"])
        self.assertEqual(data["life_lost"]["last"]["reason"], "life_lost")
        self.assertEqual(data["life_lost"]["last"]["detail"]["lives_lost"], 5)
        self.assertEqual(data["life_lost"]["last"]["detail"]["lives_after"], 15)

        self.assertTrue(data["after_restart_leak_tiers"])
        self.assertEqual(data["after_restart_last_wave_ready"], 1)

    def test_kr1_sorcerer_and_kr2_mecha_necro_frankenstein_merc_can_rally(self) -> None:
        if not (KR1_LUA_DLL.is_file() and KR1_EXE.is_file() and KR2_LUA_DLL.is_file() and KR2_EXE.is_file()):
            self.skipTest("KR1/KR2 Steam binaries not found locally")

        # KR1 Sorcerer (elemental power gating)
        kr1_lua = f"""
package.path = "{KR1_ADAPTER.parent.as_posix()}/?.lua;{COMMON_DIR.as_posix()}/?.lua;" .. package.path
package.preload["json"] = function() return _REAL_JSON end
package.preload["lib.json"] = function() return _REAL_JSON end
package.preload["socket"] = function()
    return {{ tcp = function() return {{ setoption=function() end, settimeout=function() end, bind=function() return 1 end, listen=function() return 1 end, accept=function() return nil, "timeout" end, close=function() end }} end }}
end
package.preload["hump.signal"] = function() return {{ register=function() end, emit=function() end }} end
package.preload["storage"] = function() return {{ active_slot_idx = 3 }} end
package.preload["path_db"] = function() return {{ paths = {{}} }} end
package.preload["entity_db"] = function() return {{ get_template = function() return nil end }} end
package.preload["data.tower_menus_data"] = function()
    return {{ sorcerer = {{ [4] = {{ {{ action = "tw_rally", place = 1 }}, {{ action = "upgrade_power", action_arg = "elemental", place = 2 }} }} }} }}
end
local store = {{
    level_idx = 1, level_mode = 1, level_difficulty = 2, wave_group_number = 1, wave_group_total = 5,
    lives = 20, player_gold = 500, tick = 10, tick_ts = 1.0, paused = true,
    entities = {{
        [10] = {{
            id = 10, template_name = "tower_sorcerer", pos = {{ x = 100, y = 100 }},
            tower = {{ type = "sorcerer", level = 4, holder_id = "10", spent = 500, can_be_sold = true }},
            barrack = {{ rally_range = 150, rally_pos = {{ x = 100, y = 120 }}, soldiers = {{}} }},
            powers = {{ elemental = {{ level = 0, max_level = 3, price_base = 250, price_inc = 150 }} }},
        }},
    }},
}}
director = {{ active_item = {{ store = store }}, item_name = "game" }}
game = director.active_item
local bridge = require("kr_ai_bridge")
bridge:init()
local before = bridge.dispatch_request({{ id = 1, cmd = "get_state", params = {{}} }}).data.towers[1]
store.entities[10].powers.elemental.level = 1
store.entities[10].barrack.soldiers = {{ {{ id = 801, health = {{ hp = 400, hp_max = 500, dead = false }} }} }}
store.entities[801] = store.entities[10].barrack.soldiers[1]
local after = bridge.dispatch_request({{ id = 2, cmd = "get_state", params = {{}} }}).data.towers[1]
return _REAL_JSON.encode({{ before = before, after = after }})
"""
        kr1_res = json.loads(_run_luajit_script(KR1_LUA_DLL, KR1_EXE, kr1_lua))
        self.assertFalse(kr1_res["before"]["can_rally"])
        self.assertIsNone(kr1_res["before"].get("soldiers"))
        self.assertTrue(kr1_res["after"]["can_rally"])
        self.assertEqual(kr1_res["after"]["soldiers"], {"alive": 1, "total": 1, "min_hp_ratio": 0.8})

        # KR2 Mecha (always can_rally=true, total=1), Necromancer, Frankenstein, Merc camp
        kr2_lua = f"""
package.path = "{KR2_ADAPTER.parent.as_posix()}/?.lua;{COMMON_DIR.as_posix()}/?.lua;" .. package.path
package.preload["json"] = function() return _REAL_JSON end
package.preload["lib.json"] = function() return _REAL_JSON end
package.preload["socket"] = function()
    return {{ tcp = function() return {{ setoption=function() end, settimeout=function() end, bind=function() return 1 end, listen=function() return 1 end, accept=function() return nil, "timeout" end, close=function() end }} end }}
end
package.preload["hump.signal"] = function() return {{ register=function() end, emit=function() end }} end
package.preload["storage"] = function() return {{ active_slot_idx = 3 }} end
package.preload["path_db"] = function() return {{ paths = {{}} }} end
package.preload["entity_db"] = function() return {{ get_template = function() return nil end }} end
package.preload["data.tower_menus_data"] = function()
    return {{
        mecha = {{ [4] = {{ {{ action = "tw_rally", place = 1 }} }} }},
        necromancer = {{ [4] = {{ {{ action = "tw_rally", place = 1 }} }} }},
        frankenstein = {{ [4] = {{ {{ action = "tw_rally", place = 1 }} }} }},
        merc_camp = {{ [1] = {{ {{ action = "tw_buy_soldier", action_arg = 1, place = 1 }}, {{ action = "tw_rally", place = 2 }} }} }},
    }}
end
local store = {{
    level_idx = 1, level_mode = 1, level_difficulty = 2, wave_group_number = 1, wave_group_total = 5,
    lives = 20, player_gold = 500, tick = 10, tick_ts = 1.0, paused = true,
    entities = {{
        [1] = {{
            id = 1, template_name = "tower_mech", pos = {{ x = 100, y = 100 }},
            tower = {{ type = "mecha", level = 4, holder_id = "1", spent = 500, can_be_sold = true }},
            barrack = {{ rally_range = 160, rally_pos = {{ x = 100, y = 120 }}, soldiers = {{ {{ id = 901, health = {{ hp = 100, hp_max = 100, dead = false }} }} }} }},
            powers = {{ missile = {{ level = 0, max_level = 3 }}, oil = {{ level = 0, max_level = 3 }} }},
        }},
        [2] = {{
            id = 2, template_name = "tower_necromancer", pos = {{ x = 200, y = 100 }},
            tower = {{ type = "necromancer", level = 4, holder_id = "2", spent = 500, can_be_sold = true }},
            barrack = {{ rally_range = 160, rally_pos = {{ x = 200, y = 120 }}, soldiers = {{}} }},
            powers = {{ rider = {{ level = 0, max_level = 3 }} }},
        }},
        [3] = {{
            id = 3, template_name = "tower_frankenstein", pos = {{ x = 300, y = 100 }},
            tower = {{ type = "frankenstein", level = 4, holder_id = "3", spent = 500, can_be_sold = true }},
            barrack = {{ rally_range = 160, rally_pos = {{ x = 300, y = 120 }}, soldiers = {{}} }},
            powers = {{ frankie = {{ level = 0, max_level = 3 }} }},
        }},
        [4] = {{
            id = 4, template_name = "tower_merc_camp", pos = {{ x = 400, y = 100 }},
            tower = {{ type = "merc_camp", level = 1, holder_id = "4", spent = 0, can_be_sold = false }},
            barrack = {{ rally_range = 160, rally_pos = {{ x = 400, y = 120 }}, soldiers = {{}} }},
        }},
    }},
}}
store.entities[901] = store.entities[1].barrack.soldiers[1]
director = {{ active_item = {{ store = store }}, item_name = "game" }}
game = director.active_item
local bridge = require("kr_ai_bridge")
bridge:init()
local before = bridge.dispatch_request({{ id = 1, cmd = "get_state", params = {{}} }}).data.towers
store.entities[2].powers.rider.level = 1
store.entities[3].powers.frankie.level = 1
store.entities[4].barrack.soldiers = {{
    {{ id = 911, health = {{ hp = 150, hp_max = 150, dead = false }} }},
    {{ id = 912, health = {{ hp = 75, hp_max = 150, dead = false }} }},
}}
store.entities[911] = store.entities[4].barrack.soldiers[1]
store.entities[912] = store.entities[4].barrack.soldiers[2]
local after = bridge.dispatch_request({{ id = 2, cmd = "get_state", params = {{}} }}).data.towers
return _REAL_JSON.encode({{ before = before, after = after }})
"""
        kr2_res = json.loads(_run_luajit_script(KR2_LUA_DLL, KR2_EXE, kr2_lua))
        b_map = {str(t["holder_id"]): t for t in kr2_res["before"]}
        a_map = {str(t["holder_id"]): t for t in kr2_res["after"]}

        # Mecha is immediately rallyable with total=1
        self.assertTrue(b_map["1"]["can_rally"])
        self.assertEqual(b_map["1"]["soldiers"], {"alive": 1, "total": 1, "min_hp_ratio": 1})
        # Necromancer, Frankenstein, Merc camp are NOT rallyable until unlocked/hired
        self.assertFalse(b_map["2"]["can_rally"])
        self.assertFalse(b_map["3"]["can_rally"])
        self.assertFalse(b_map["4"]["can_rally"])
        # After unlocking/hiring
        self.assertTrue(a_map["2"]["can_rally"])
        self.assertEqual(a_map["2"]["soldiers"]["total"], 1)
        self.assertTrue(a_map["3"]["can_rally"])
        self.assertEqual(a_map["3"]["soldiers"]["total"], 1)
        self.assertTrue(a_map["4"]["can_rally"])
        self.assertEqual(a_map["4"]["soldiers"], {"alive": 2, "total": 2, "min_hp_ratio": 0.5})


class TestBatch1PythonTacticsAndMCP(unittest.TestCase):
    def test_lead_projection_zero_for_blocked_or_stunned_and_single_slow(self) -> None:
        paths = _make_straight_paths()
        sp = _build_sampled_paths(paths)

        # Blocked -> 0 lead even with nonzero speed
        blocked = {"pos": {"x": 100.0, "y": 400.0}, "speed": 60.0, "effective_speed": 0.0, "blocked": True, "path_index": 1}
        self.assertEqual(project_enemy_lead_pos(blocked, sp, lead_seconds=1.5), (100.0, 400.0))

        # Blocked with effective_speed omitted -> still 0 lead
        blocked_legacy = {"pos": {"x": 150.0, "y": 400.0}, "speed": 60.0, "blocked": True, "path_index": 1}
        self.assertEqual(project_enemy_lead_pos(blocked_legacy, sp, lead_seconds=1.5), (150.0, 400.0))

        # Stunned -> 0 lead
        stunned = {"pos": {"x": 180.0, "y": 400.0}, "speed": 60.0, "effective_speed": 0.0, "stunned": True, "path_index": 1}
        self.assertEqual(project_enemy_lead_pos(stunned, sp, lead_seconds=1.0), (180.0, 400.0))

        # Slowed: effective_speed=30 already reflects mod_slow(0.5); must advance ~30px, NOT 15px!
        slowed = {
            "pos": {"x": 100.0, "y": 400.0},
            "speed": 30.0,
            "effective_speed": 30.0,
            "slow_factor": 0.5,
            "path_index": 1,
        }
        lx, ly = project_enemy_lead_pos(slowed, sp, lead_seconds=1.0)
        self.assertGreaterEqual(lx, 128.0)
        self.assertLessEqual(lx, 145.0)
        self.assertAlmostEqual(ly, 400.0, places=1)

        # Cluster lead_pos on a blocked group stays directly on top of them
        clusters = compute_enemy_clusters(
            [
                {
                    "id": 1,
                    "pos": {"x": 200.0, "y": 400.0},
                    "hp": 150,
                    "lives_cost": 1,
                    "speed": 60.0,
                    "effective_speed": 0.0,
                    "blocked": True,
                    "path_index": 1,
                    "nodes_to_goal": 20,
                }
            ],
            paths,
            lead_seconds=1.5,
        )
        self.assertEqual(len(clusters), 1)
        self.assertAlmostEqual(clusters[0]["lead_pos"]["x"], 200.0, delta=6.0)

    def test_upgrade_range_coverage_unaffordable_shortfall_and_advisor_compactness(self) -> None:
        paths = _make_straight_paths()
        tower = {
            "id": 102,
            "holder_id": "2",
            "template_name": "tower_archer_1",
            "type": "archer",
            "level": 1,
            "is_holder": False,
            "constructing": False,
            "can_rally": False,
            "refund_gold": 60,
            "attack_range": 110.0,
            "pos": {"x": 300.0, "y": 355.0},
            "range_offset": {"x": 0.0, "y": 0.0},
            "build_options": [],
            "upgrade_options": [
                {"template": "tower_archer_2", "target_template": "tower_archer_2", "price": 110, "affordable": False, "range": 220.0},
            ],
            "power_options": [
                {"power": "poison", "level": 0, "max_level": 3, "maxed": False, "price": 200, "affordable": False},
            ],
        }
        analysis = analyze_tower_upgrade_ranges(tower, paths, gold=80)
        self.assertEqual(analysis["current_covered_paths"], [1])
        self.assertEqual(analysis["refund_gold"], 60)
        up = analysis["upgrade_options"][0]
        self.assertFalse(up["affordable"])
        self.assertEqual(up["shortfall"], 30)
        self.assertEqual(up["new_paths"], [2])
        self.assertGreater(up["length_delta"], 100.0)
        self.assertEqual(analysis["power_options"][0]["shortfall"], 120)

        # Verify advisor puts compact shortfall hints in observe(), NOT full upgrade_analysis
        state = {
            "game": "kr3",
            "screen": "game",
            "in_battle": True,
            "active_slot_idx": 3,
            "paused": True,
            "battle": {
                "level_idx": 1,
                "level_mode": 1,
                "level_difficulty": 2,
                "wave_group_number": 1,
                "wave_group_total": 6,
                "next_wave_group_ready": True,
                "next_wave": {
                    "ready": True,
                    "wave_number": 2,
                    "paths": [1, 2],
                    "has_flying": True,
                    "countdown_sec": 7.5,
                    "early_call_gold": 8,
                    "enemies": [{"template": "enemy_gnoll_reaver", "count": 4}, {"template": "?", "count": 2}],
                },
                "lives": 20,
                "gold": 80,
                "tick": 100,
                "tick_ts": 3.3,
            },
            "towers": [
                tower,
                {
                    "id": 101,
                    "holder_id": "1",
                    "template_name": "tower_holder",
                    "type": "holder",
                    "level": 0,
                    "is_holder": True,
                    "constructing": False,
                    "can_rally": False,
                    "pos": {"x": 150.0, "y": 360.0},
                    "build_options": [
                        {"template": "tower_build_barrack", "price": 100, "affordable": False},
                        {"template": "tower_build_mage", "price": 90, "affordable": False},
                    ],
                    "upgrade_options": [],
                    "power_options": [],
                },
            ],
            "heroes": [],
            "abilities": [],
            "enemies": [],
            "paths": paths,
        }
        digest = summarize_state(state)
        self.assertEqual(digest["battle"]["next_wave"]["wave"], 2)
        self.assertEqual(digest["battle"]["next_wave"]["early_call_gold"], 8)
        t_by_slot = {t["slot"]: t for t in digest["towers"]}
        self.assertEqual(t_by_slot["T2"]["refund_gold"], 60)
        self.assertEqual(
            t_by_slot["T2"]["next_upgrades"],
            [
                {"template": "tower_archer_2", "price": 110, "need": 30},
                {"power": "poison", "price": 200, "need": 120},
            ],
        )
        self.assertNotIn("upgrade_analysis", t_by_slot["T2"])
        self.assertEqual(t_by_slot["T1"]["min_build_cost"], 90)

    def test_blackbox_towers_at_leak_and_notes_observed_waves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / "runs"
            notes_dir = Path(tmp) / "notes"
            rec = BlackboxRecorder(game_id="kr3", level_idx=2, level_mode=1, level_difficulty=2, data_dir=runs_dir)

            # Wave 1 polled twice with same enemy ID (101) -> counts once!
            st_w1 = {
                "game": "kr3",
                "battle": {"level_idx": 2, "level_mode": 1, "level_difficulty": 2, "wave_group_number": 1, "lives": 20, "gold": 120, "tick": 50},
                "towers": [
                    {"id": 1, "holder_id": "1", "template_name": "tower_holder", "is_holder": True, "level": 0},
                    {"id": 2, "holder_id": "2", "template_name": "tower_archer_1", "is_holder": False, "level": 1},
                ],
                "enemies": [
                    {"id": 101, "template_name": "enemy_gnoll_reaver", "hp_max": 100, "path_index": 1},
                    {"id": 102, "template_name": "enemy_gnoll_reaver", "hp_max": 100, "path_index": 1},
                ],
            }
            rec.record_state(st_w1)
            rec.record_state(st_w1)

            # Wave 2: enemy 101 still alive from Wave 1 (must NOT be misattributed to Wave 2!), plus new 201 on path 2
            st_w2 = {
                "game": "kr3",
                "battle": {"level_idx": 2, "level_mode": 1, "level_difficulty": 2, "wave_group_number": 2, "lives": 19, "gold": 150, "tick": 180},
                "towers": [
                    {"id": 2, "holder_id": "2", "template_name": "tower_archer_2", "is_holder": False, "level": 2},
                ],
                "enemies": [
                    {"id": 101, "template_name": "enemy_gnoll_reaver", "hp_max": 100, "path_index": 1},
                    {"id": 201, "template_name": "enemy_hyena", "hp_max": 120, "path_index": 2},
                ],
            }
            rec.record_state(st_w2)
            rec.record_events(
                [
                    {
                        "seq": 1,
                        "type": "enemy_leaked",
                        "wave": 2,
                        "tick": 185,
                        "data": {"template_name": "enemy_hyena", "path_index": 2, "lives_cost": 1, "idle_gold": 150},
                    }
                ]
            )

            analysis = rec.analyze()
            self.assertEqual(analysis["observed_waves"]["1"], {"paths": [1], "enemies": {"enemy_gnoll_reaver": 2}})
            self.assertEqual(analysis["observed_waves"]["2"], {"paths": [2], "enemies": {"enemy_hyena": 1}})
            self.assertEqual(
                analysis["leak_events"][0]["towers_at_leak"],
                [{"slot": "T2", "template": "tower_archer_2", "level": 2}],
            )

            note, _ = update_note_from_analysis(analysis, data_dir=notes_dir)
            self.assertEqual(note["observed_waves"]["1"], {"paths": [1], "enemies": {"enemy_gnoll_reaver": 2}})
            self.assertEqual(note["observed_waves"]["2"], {"paths": [2], "enemies": {"enemy_hyena": 1}})

            # Second run observes higher count + extra path on wave 2 -> merged cleanly
            analysis2 = dict(analysis)
            analysis2["observed_waves"] = {"2": {"paths": [1, 2], "enemies": {"enemy_hyena": 3}}}
            update_note_from_analysis(analysis2, data_dir=notes_dir)
            loaded = load_note("kr3", 2, 1, 2, data_dir=notes_dir)
            self.assertEqual(loaded["observed_waves"]["2"], {"paths": [1, 2], "enemies": {"enemy_hyena": 3}})

    def test_visualizer_merges_colocated_spawns_adds_mid_path_labels_and_highlights_next_wave(self) -> None:
        state = {
            "game": "kr3",
            "paused": True,
            "battle": {
                "level_idx": 5,
                "wave_group_number": 2,
                "wave_group_total": 12,
                "gold": 250,
                "lives": 20,
                "next_wave": {"ready": True, "wave_number": 3, "paths": [3], "enemies": []},
            },
            "paths": [
                {"path_index": 1, "active": True, "waypoints": [{"x": 80, "y": 180}, {"x": 400, "y": 200}, {"x": 880, "y": 350}]},
                {"path_index": 2, "active": True, "waypoints": [{"x": 80, "y": 420}, {"x": 380, "y": 460}, {"x": 880, "y": 350}]},
                {"path_index": 3, "active": True, "waypoints": [{"x": 82, "y": 418}, {"x": 400, "y": 380}, {"x": 880, "y": 350}]},
                {"path_index": 5, "active": True, "waypoints": [{"x": 79, "y": 422}, {"x": 420, "y": 320}, {"x": 880, "y": 350}]},
                {"path_index": 6, "active": True, "waypoints": [{"x": 81, "y": 419}, {"x": 450, "y": 260}, {"x": 880, "y": 350}]},
            ],
            "towers": [],
            "heroes": [],
            "enemies": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "overlay.png"
            meta = render_tactical_map(state, out, max_side=1024)
            self.assertTrue(out.is_file())
            self.assertIn("S1", meta["spawn_labels"])
            self.assertIn("!S2/S3/S5/S6", meta["spawn_labels"])
            self.assertEqual(meta["mid_path_labels"], ["P1", "P2", "P3", "P5", "P6"])
            with PILImage.open(out) as im:
                self.assertLessEqual(max(im.size), 1024)

    def test_session_game_id_directory_isolation_and_tower_inspect_and_new_pause_events(self) -> None:
        mock1 = _MockBridgeServer()
        mock3 = _MockBridgeServer()
        mock1.state["game"] = "kr1"
        mock3.state["game"] = "kr3"
        # Add an unaffordable upgrade with wider range on mock3 tower 30
        mock3.state["towers"][1]["attack_range"] = 110.0
        mock3.state["towers"][1]["refund_gold"] = 70
        mock3.state["towers"][1]["upgrade_options"] = [
            {"template": "tower_archer_2", "target_template": "tower_archer_2", "price": 500, "affordable": False, "range": 260.0}
        ]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                sandbox = Path(tmp)
                mcp1, sess1 = create_server(host="127.0.0.1", port=mock1.port, data_dir=sandbox)
                mcp3, sess3 = create_server(host="127.0.0.1", port=mock3.port, data_dir=sandbox)
                sess1.poll_interval = 0.02
                sess3.poll_interval = 0.02
                try:
                    # Both render overlays into the SAME --data-dir -> isolated by game_id!
                    r1 = asyncio.run(mcp1.call_tool("observe", {"include_map": True}))
                    r3 = asyncio.run(mcp3.call_tool("observe", {"include_map": True}))
                    self.assertFalse(r1.is_error)
                    self.assertFalse(r3.is_error)
                    self.assertTrue((sandbox / "KR1" / "latest_overlay.png").is_file())
                    self.assertTrue((sandbox / "KR3 Origins" / "latest_overlay.png").is_file())
                    self.assertFalse((sandbox / "latest_overlay.png").exists())

                    # Both trigger defeat -> runs/ and notes/ isolated under kr1/ and kr3/
                    mock1.unpause_behavior = "defeat"
                    mock3.unpause_behavior = "defeat"
                    e1 = asyncio.run(
                        mcp1.call_tool(
                            "execute",
                            {
                                "max_seconds": 3.0,
                                "pause_on": ["life_lost", "next_wave_ready", "path_activated", "build_complete"],
                                "leak_critical_nodes": 8.0,
                                "leak_critical_eta": 2.0,
                            },
                        )
                    )
                    e3 = asyncio.run(mcp3.call_tool("execute", {"max_seconds": 3.0}))
                    self.assertFalse(e1.is_error)
                    self.assertFalse(e3.is_error)

                    attr1 = json.loads(e1.content[0].text)["attribution"]
                    attr3 = json.loads(e3.content[0].text)["attribution"]
                    self.assertEqual(Path(attr1["note_file"]).parent, sandbox / "KR1" / "notes")
                    self.assertEqual(Path(attr1["run_file"]).parent, sandbox / "KR1" / "runs")
                    self.assertEqual(Path(attr3["note_file"]).parent, sandbox / "KR3 Origins" / "notes")
                    self.assertEqual(Path(attr3["run_file"]).parent, sandbox / "KR3 Origins" / "runs")

                    # Verify new auto_pause params forwarded cleanly to bridge
                    cfg_calls = [p for c, p in mock1.received_cmds if c == "configure_auto_pause"]
                    self.assertTrue(cfg_calls[-1]["life_lost"])
                    self.assertTrue(cfg_calls[-1]["next_wave_ready"])
                    self.assertTrue(cfg_calls[-1]["path_activated"])
                    self.assertTrue(cfg_calls[-1]["build_complete"])
                    self.assertEqual(cfg_calls[-1]["leak_critical_nodes"], 8.0)
                    self.assertEqual(cfg_calls[-1]["leak_critical_eta"], 2.0)

                    # Verify inspect(target="tower") exposes upgrade_analysis with unaffordable shortfall & range coverage
                    insp = asyncio.run(mcp3.call_tool("inspect", {"target": "tower", "holder_id": "30"}))
                    self.assertFalse(insp.is_error)
                    insp_data = json.loads(insp.content[0].text)
                    ua = insp_data["upgrade_analysis"]
                    self.assertEqual(ua["refund_gold"], 70)
                    self.assertEqual(ua["upgrade_options"][0]["price"], 500)
                    self.assertFalse(ua["upgrade_options"][0]["affordable"])
                    self.assertEqual(ua["upgrade_options"][0]["shortfall"], 320)
                    self.assertGreater(ua["upgrade_options"][0]["covered_length"], ua["current_covered_length"])
                finally:
                    sess1.close()
                    sess3.close()
        finally:
            mock1.close()
            mock3.close()


if __name__ == "__main__":
    unittest.main()
