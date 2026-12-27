"""Offline unit & integration tests for KR1 and KR2 adapters using each game's real lua51.dll + lib/json.lua.

Covers:
1. Real KR1 & KR2 LuaJIT 2.0.4 VM execution (both LUA_PATH require and dofile relative-path fallback).
2. Slot 1 hard write-guard (SLOT_1_PROTECTED / NO_ACTIVE_SLOT).
3. Stage 1 locked_towers fairness cap (Campaign & Iron mode) + special menu actions safe skipping
   (tw_unblock / tw_none / tw_point / tw_buy_soldier / tw_buy_attack with integer action_arg).
4. 2-ability-slot contract (power_1 + power_2 only, power_3 == nil & slot=3 rejected with INVALID_ABILITY).
5. Hero-free gameplay (KR1 Stages 1-3 & KR2 L1 W0-W3: heroes=[], HERO_ABSENT on move_hero) + hero lifecycle.
6. Notification dismissal (TUTORIAL_1 / TIP_HEROES) and RELEASE-mode deferred restart keepalive (without game_init).
7. scripts/launch_kr1.cmd and scripts/launch_kr2.cmd dual-path LUA_PATH & fail-fast verification.
8. Python tactics/ (topology, advisor, visualizer, blackbox, notes) smoke on real KR1/KR2 JSON snapshots
   with heroes=[] and 2 abilities (0 errors, clean kr1/kr2 game_id isolation).
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMON_DIR = REPO_ROOT / "adapters" / "love2d_common"

KR1_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush")
KR1_LUA_DLL = KR1_DIR / "lua51.dll"
KR1_EXE = KR1_DIR / "Kingdom Rush.exe"
KR1_ADAPTER = REPO_ROOT / "adapters" / "kr1" / "kr_ai_bridge.lua"
KR1_LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr1.cmd"

KR2_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush Frontiers")
KR2_LUA_DLL = KR2_DIR / "lua51.dll"
KR2_EXE = KR2_DIR / "Kingdom Rush Frontiers.exe"
KR2_ADAPTER = REPO_ROOT / "adapters" / "kr2" / "kr_ai_bridge.lua"
KR2_LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr2.cmd"

from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import load_note, note_path_for, update_note_from_analysis
from tactics.topology import analyze_tower_topology
from tactics.visualizer import render_tactical_map


def _run_luajit_script(dll_path: Path, exe_path: Path, lua_source: str) -> str:
    """Execute a Lua script inside a game's real LuaJIT 2.0.4 VM with its real embedded lib/json.lua."""
    lua = ctypes.CDLL(str(dll_path))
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
    if not L:
        raise AssertionError("luaL_newstate() returned NULL")
    try:
        lua.luaL_openlibs(L)
        with zipfile.ZipFile(exe_path, "r") as zf:
            json_bc = zf.read("lib/json.lua")
        if lua.luaL_loadbuffer(L, json_bc, len(json_bc), b"@lib/json.lua") != 0:
            raise AssertionError(f"Failed to load embedded lib/json.lua from {exe_path}")
        if lua.lua_pcall(L, 0, 1, 0) != 0:
            raise AssertionError(f"Failed to init embedded lib/json.lua from {exe_path}")
        lua.lua_setfield(L, LUA_GLOBALSINDEX, b"_REAL_JSON")

        code = lua_source.encode("utf-8")
        load_rc = lua.luaL_loadbuffer(L, code, len(code), b"=kr_test_harness")
        if load_rc != 0:
            n = ctypes.c_size_t()
            err_msg = lua.lua_tolstring(L, -1, ctypes.byref(n)).decode("utf-8", errors="replace")
            raise AssertionError(f"Lua compile error: {err_msg}")
        run_rc = lua.lua_pcall(L, 0, 1, 0)
        if run_rc != 0:
            n = ctypes.c_size_t()
            err_msg = lua.lua_tolstring(L, -1, ctypes.byref(n)).decode("utf-8", errors="replace")
            raise AssertionError(f"Lua runtime error: {err_msg}")
        n = ctypes.c_size_t()
        raw = lua.lua_tolstring(L, -1, ctypes.byref(n))
        return raw.decode("utf-8") if raw else ""
    finally:
        lua.lua_close(L)


def _build_game_harness(
    *,
    game_id: str,
    version_str: str,
    adapter_path: Path,
    use_lua_path: bool,
    hero_template_name: str,
    hero_skills_lua: str,
    special_menu_lua: str,
    special_tower_entity_lua: str,
    blocked_holder_type: str,
) -> str:
    adapter_lua = str(adapter_path).replace("\\", "/")
    adapter_dir_lua = str(adapter_path.parent).replace("\\", "/")
    common_dir_lua = str(COMMON_DIR).replace("\\", "/")
    load_snippet = (
        f'package.path = "{adapter_dir_lua}/?.lua;{common_dir_lua}/?.lua;" .. package.path\n'
        'local bridge = require("kr_ai_bridge")'
        if use_lua_path
        else f'local bridge = dofile("{adapter_lua}")'
    )

    return f"""
package.loaded["json"] = _REAL_JSON

local mock_server_opts = {{}}
local mock_server = {{
    setoption = function(self, k, v) mock_server_opts[k] = v; return 1 end,
    bind = function(self, h, p) mock_server_opts.host = h; mock_server_opts.port = p; return 1 end,
    listen = function(self, n) mock_server_opts.listen = n; return 1 end,
    settimeout = function(self, t) mock_server_opts.timeout = t; return 1 end,
    accept = function(self) return nil, "timeout" end,
    close = function(self) end,
}}
package.loaded["socket"] = {{ tcp = function() return mock_server end }}

KR_GAME = "{game_id}"
version = {{ string = "{version_str}" }}
F_FLYING = 128
NF_RALLY = 4
NF_POWER_1 = 8
GUI_MODE_POWER_1 = 3
TERRAIN_LAND = 1
TERRAIN_WATER = 2
TERRAIN_CLIFF = 4
TERRAIN_FAERIE = 64
TERRAIN_ICE = 128

local signals_emitted = {{}}
local signal_handlers = {{}}
package.loaded["hump.signal"] = {{
    register = function(name, fn)
        signal_handlers[name] = signal_handlers[name] or {{}}
        table.insert(signal_handlers[name], fn)
    end,
    emit = function(name, ...)
        table.insert(signals_emitted, name)
        local hs = signal_handlers[name]
        if hs then
            for _, fn in ipairs(hs) do fn(...) end
        end
    end,
}}
package.loaded["sound_db"] = {{ queue = function() end }}
package.loaded["klua.vector"] = {{ v = function(x, y) return {{ x = x, y = y }} end }}
package.loaded["utils"] = {{
    is_inside_ellipse = function(pt, c, r)
        local dx = pt.x - c.x
        local dy = (pt.y - c.y) / 0.7
        return (dx * dx + dy * dy) <= (r * r)
    end,
}}

local mock_storage = {{ active_slot_idx = 3 }}
package.loaded["storage"] = mock_storage

local templates = {{
    tower_build_archer = {{ build_name = "tower_archer_1", tower = {{ type = "build_animation", level = 1, price = 0 }} }},
    tower_build_barrack = {{ build_name = "tower_barrack_1", tower = {{ type = "build_animation", level = 1, price = 0 }} }},
    tower_build_mage = {{ build_name = "tower_mage_1", tower = {{ type = "build_animation", level = 1, price = 0 }} }},
    tower_build_engineer = {{ build_name = "tower_engineer_1", tower = {{ type = "build_animation", level = 1, price = 0 }} }},
    tower_archer_1 = {{ tower = {{ type = "archer", level = 1, price = 70, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_archer_2 = {{ tower = {{ type = "archer", level = 2, price = 110, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_barrack_1 = {{ tower = {{ type = "barrack", level = 1, price = 70, can_be_sold = true, refund_factor = 0.6 }}, barrack = {{ rally_range = 150, rally_pos = {{ x = 300, y = 400 }} }} }},
    tower_barrack_2 = {{ tower = {{ type = "barrack", level = 2, price = 110, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_mage_1 = {{ tower = {{ type = "mage", level = 1, price = 100, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_engineer_1 = {{ tower = {{ type = "engineer", level = 1, price = 125, can_be_sold = true, refund_factor = 0.6 }} }},
}}
package.loaded["entity_db"] = {{ get_template = function(self, name) return templates[name] end }}

package.loaded["data.tower_menus_data"] = {{
    holder = {{
        [1] = {{
            {{ action = "tw_upgrade", action_arg = "tower_build_archer", place = 1 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_barrack", place = 2 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_mage", place = 3 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_engineer", place = 4 }},
        }},
    }},
    archer = {{
        [1] = {{
            {{ action = "tw_upgrade", action_arg = "tower_archer_2", place = 5 }},
            {{ action = "tw_sell", place = 9 }},
        }},
    }},
    {special_menu_lua}
}}

package.loaded["path_db"] = {{
    paths = {{
        {{
            {{
                {{ x = 100, y = 400 }}, {{ x = 250, y = 400 }}, {{ x = 400, y = 400 }},
                {{ x = 550, y = 400 }}, {{ x = 700, y = 400 }}, {{ x = 900, y = 400 }},
            }},
        }},
    }},
    is_path_active = function(self, pi) return true end,
    nodes_to_goal = function(self, np) return 30 - (np.ni or 0) end,
    nodes_from_start = function(self, np) return np.ni or 0 end,
    valid_node_nearby = function(self, x, y) return x >= 100 and x <= 900 and math.abs(y - 400) <= 60 end,
}}
package.loaded["grid_db"] = {{
    cell_is = function(self, x, y, mask)
        if mask == TERRAIN_CLIFF then return y > 700 end
        return false
    end,
    cell_is_only = function(self, x, y, mask)
        return y <= 700
    end,
    find_waypoints = function(self, p1, p2, dest, vt)
        if dest.x < 0 then return nil end
        return {{ dest }}
    end,
}}

local next_eid = 500
local function make_power_btn(slot, mode)
    return {{
        slot = slot,
        mode = mode,
        cooldown_time = (slot == 1 and 80 or 10),
        cooldown_view = {{ start_ts = 0 }},
        fired = {{}},
        is_disabled = function(self) return self.mode == "locked" or self.mode == "cooldown" end,
        fire = function(self, x, y)
            table.insert(self.fired, {{ x = x, y = y }})
            self.mode = "cooldown"
            self.cooldown_view.start_ts = game.store.ts
        end,
    }}
end

local pending_inserts = {{}}
local pending_removals = {{}}

local holder1 = {{
    id = 10,
    template_name = "tower_holder",
    pos = {{ x = 350, y = 320 }},
    tower = {{ holder_id = "1", type = "holder", level = 1, spent = 0, can_be_sold = false }},
    tower_holder = {{ blocked = false }},
}}
local special_tower = {special_tower_entity_lua}
local blocked_holder = {{
    id = 21,
    template_name = "tower_holder_blocked",
    pos = {{ x = 750, y = 320 }},
    tower = {{ holder_id = "3", type = "{blocked_holder_type}", level = 1, spent = 0, can_be_sold = false }},
    tower_holder = {{ blocked = true, unblock_price = 100 }},
}}

local store = {{
    level_idx = 1,
    level_mode = 1,
    level_difficulty = 2,
    wave_group_number = 0,
    wave_group_total = 6,
    waves_finished = false,
    next_wave_group_ready = {{ group_idx = 1 }},
    lives = 20,
    player_gold = 350,
    player_score = 0,
    tick = 10,
    tick_ts = 0.5,
    ts = 0.5,
    tick_length = 1 / 30,
    paused = true,
    restart_count = 0,
    game_outcome = nil,
    level = {{
        locked_towers = {{ "tower_archer_2", "tower_barrack_2", "tower_engineer_2", "tower_mage_2" }},
        max_upgrade_level = 5,
    }},
    entities = {{
        [10] = holder1,
        [20] = special_tower,
        [21] = blocked_holder,
        [100] = {{
            id = 100,
            template_name = "enemy_goblin",
            pos = {{ x = 250, y = 400 }},
            enemy = {{ lives_cost = 1 }},
            health = {{ hp = 30, hp_max = 30, dead = false, armor = 0, magic_armor = 0 }},
            motion = {{ max_speed = 40 }},
            vis = {{ flags = 0 }},
            nav_path = {{ pi = 1, spi = 1, ni = 5 }},
        }},
    }},
}}

local noti_hide_calls = 0
local noti_hide_args = -1
local restart_calls = 0

game = {{
    item_name = "game",
    store = store,
    simulation = {{
        do_tick = function(self)
            for _, e in ipairs(pending_inserts) do store.entities[e.id] = e end
            pending_inserts = {{}}
            for _, id in ipairs(pending_removals) do store.entities[id] = nil end
            pending_removals = {{}}

            store.tick = store.tick + 1
            store.tick_ts = store.tick_ts + store.tick_length
            store.ts = store.tick_ts

            for id, e in pairs(store.entities) do
                if e.tower and e.tower.upgrade_to then
                    local target = e.tower.upgrade_to
                    e.tower.upgrade_to = nil
                    local tpl = templates[target]
                    local built = tpl.build_name and templates[tpl.build_name] or tpl
                    local cost = built.tower.price or 0
                    store.player_gold = store.player_gold - cost
                    next_eid = next_eid + 1
                    local ne = {{
                        id = next_eid,
                        template_name = tpl.build_name or target,
                        pos = {{ x = e.pos.x, y = e.pos.y }},
                        tower = {{
                            holder_id = e.tower.holder_id,
                            type = built.tower.type,
                            level = built.tower.level,
                            spent = (e.tower.spent or 0) + cost,
                            can_be_sold = true,
                            refund_factor = 0.6,
                        }},
                    }}
                    table.insert(pending_inserts, ne)
                    table.insert(pending_removals, id)
                end
            end
        end,
    }},
    game_gui = {{
        pauseview = {{ hidden = true }},
        notiview = {{
            hidden = false,
            hide = function(self, ...)
                noti_hide_calls = noti_hide_calls + 1
                noti_hide_args = select("#", ...)
                self.hidden = true
                store.paused = false
            end,
        }},
        -- KR1 and KR2 have ONLY power_1 and power_2; power_3 is nil!
        power_1 = make_power_btn(1, "ready"),
        power_2 = make_power_btn(2, "ready"),
        power_3 = nil,
        list_heroes = function(self) return {{}} end,
        restart_game = function(self)
            restart_calls = restart_calls + 1
            -- RELEASE build skips game:init_debug() -> custom_script:game_init() is NOT called!
            -- Instead game:restart() increments store.restart_count and resets battle state.
            store.restart_count = (store.restart_count or 0) + 1
            store.tick = 0
            store.tick_ts = 0
            store.wave_group_number = 0
            store.player_gold = 350
            store.paused = false
        end,
    }},
}}
director = {{ active_item = game }}

{load_snippet}

assert(custom_script == bridge, "global custom_script not bound")
assert(bridge:init() == true, "bridge:init failed")
assert(mock_server_opts.host == "127.0.0.1" and mock_server_opts.port == 18770, "bad bind")
local orig_server = bridge.server

-- 1. Ping & initial state (heroes=[] + 2 abilities + special menu actions safe + notification_open=true)
local r_ping = bridge.dispatch_request({{ id = 1, cmd = "ping" }})
assert(r_ping.ok and r_ping.data.game == "{game_id}" and r_ping.data.version == "{version_str}", "ping mismatch")

local r_state0 = bridge.dispatch_request({{ id = 2, cmd = "get_state" }})
assert(r_state0.ok, "get_state failed")
assert(r_state0.data.game == "{game_id}", "state.game mismatch")
assert(#r_state0.data.heroes == 0, "expected heroes=[] initially")
assert(#r_state0.data.abilities == 2, "expected exactly 2 abilities (no power_3)")
assert(r_state0.data.abilities[1].id == "power_1" and r_state0.data.abilities[2].id == "power_2", "unexpected ability ids")
assert(r_state0.data.notification_open == true, "expected notification_open=true")

-- 2. Slot 1 hard redline + nil slot guard
mock_storage.active_slot_idx = 1
local r_s1_build = bridge.dispatch_request({{ id = 3, cmd = "build_tower", params = {{ holder_id = "1", template = "tower_build_archer" }} }})
assert((not r_s1_build.ok) and r_s1_build.error.code == "SLOT_1_PROTECTED", "Slot 1 build must fail")
local r_s1_restart = bridge.dispatch_request({{ id = 4, cmd = "restart_level" }})
assert((not r_s1_restart.ok) and r_s1_restart.error.code == "SLOT_1_PROTECTED", "Slot 1 restart must fail")
mock_storage.active_slot_idx = nil
local r_snil = bridge.dispatch_request({{ id = 5, cmd = "dismiss_notification" }})
assert((not r_snil.ok) and r_snil.error.code == "NO_ACTIVE_SLOT", "nil slot must fail")
mock_storage.active_slot_idx = 3

-- 3. Dismiss notification keeps game paused & calls notiview:hide() with 0 args
local r_noti = bridge.dispatch_request({{ id = 6, cmd = "dismiss_notification" }})
assert(r_noti.ok and noti_hide_calls == 1 and noti_hide_args == 0, "dismiss_notification failed")
assert(store.paused == true and r_noti.data.notification_open == false, "dismiss must keep paused")

-- 4. Iron mode tower_build_archer lock check, blocked holder check, then Campaign build + L2 UPGRADE_LOCKED check
local r_blk = bridge.dispatch_request({{ id = 70, cmd = "build_tower", params = {{ holder_id = "3", template = "tower_build_archer" }} }})
assert((not r_blk.ok) and r_blk.error.code == "HOLDER_BLOCKED", "Blocked holder build must fail with HOLDER_BLOCKED")
store.level.locked_towers = {{ "tower_build_archer", "tower_archer_2", "tower_barrack_2", "tower_engineer_2", "tower_mage_2" }}
local r_iron = bridge.dispatch_request({{ id = 7, cmd = "build_tower", params = {{ holder_id = "1", template = "tower_build_archer" }} }})
assert((not r_iron.ok) and r_iron.error.code == "TOWER_LOCKED", "Iron locked build must fail with TOWER_LOCKED")

store.level.locked_towers = {{ "tower_archer_2", "tower_barrack_2", "tower_engineer_2", "tower_mage_2" }}
local r_bld = bridge.dispatch_request({{ id = 8, cmd = "build_tower", params = {{ holder_id = "1", template = "tower_build_archer" }} }})
assert(r_bld.ok and r_bld.data.cost == 70 and store.player_gold == 280, "Campaign build failed")
assert(r_bld.data.tower and #r_bld.data.tower.upgrade_options == 0, "Locked L2 must be hidden from upgrade_options")

local r_upg_lock = bridge.dispatch_request({{ id = 9, cmd = "upgrade_tower", params = {{ holder_id = "1", template = "tower_archer_2" }} }})
assert((not r_upg_lock.ok) and r_upg_lock.error.code == "UPGRADE_LOCKED", "L1 stage must reject L2 upgrade")

-- 5. Abilities: slot 3 / power_3 rejected with INVALID_ABILITY; power_1 & power_2 work + terrain validated
local r_p3a = bridge.dispatch_request({{ id = 10, cmd = "cast_ability", params = {{ ability_id = "power_3", x = 300, y = 400 }} }})
assert((not r_p3a.ok) and r_p3a.error.code == "INVALID_ABILITY", "power_3 must return INVALID_ABILITY")
local r_p3b = bridge.dispatch_request({{ id = 11, cmd = "cast_ability", params = {{ slot = 3, x = 300, y = 400 }} }})
assert((not r_p3b.ok) and r_p3b.error.code == "INVALID_ABILITY", "slot=3 must return INVALID_ABILITY")
local r_p1_bad = bridge.dispatch_request({{ id = 12, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 300, y = 750 }} }})
assert((not r_p1_bad.ok) and r_p1_bad.error.code == "INVALID_TERRAIN", "cliff power_1 must fail")
local r_p1_ok = bridge.dispatch_request({{ id = 13, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 300, y = 400 }} }})
assert(r_p1_ok.ok and #game.game_gui.power_1.fired == 1, "power_1 fire failed")
local r_p2_ok = bridge.dispatch_request({{ id = 14, cmd = "cast_ability", params = {{ ability_id = "power_2", x = 400, y = 400 }} }})
assert(r_p2_ok.ok and #game.game_gui.power_2.fired == 1, "power_2 fire failed")

-- 6. Hero absent (KR1 L1-3 / KR2 L1 W0-W3) -> HERO_ABSENT; then spawn hero -> move_hero + hero_low_hp + hero_died
local r_mh0 = bridge.dispatch_request({{ id = 15, cmd = "move_hero", params = {{ x = 300, y = 400 }} }})
assert((not r_mh0.ok) and r_mh0.error.code == "HERO_ABSENT", "move_hero with no hero must return HERO_ABSENT")

-- Capture real hero-free JSON snapshot for Python tactics/ smoke test!
local snapshot_json = _REAL_JSON.encode(bridge.dispatch_request({{ id = 16, cmd = "get_state" }}).data)

-- Spawn hero and verify movement, low_hp, and death auto-pause
local hero_ent = {{
    id = 777,
    template_name = "{hero_template_name}",
    pos = {{ x = 250, y = 400 }},
    hero = {{ level = 1, xp = 0, skills = {hero_skills_lua} }},
    health = {{ hp = 300, hp_max = 300, dead = false }},
    nav_rally = {{ pos = {{ x = 250, y = 400 }}, center = {{ x = 250, y = 400 }}, new = false, requires_node_nearby = true }},
    nav_grid = {{ valid_terrains = TERRAIN_LAND, valid_terrains_dest = TERRAIN_LAND, ignore_waypoints = false }},
}}
store.entities[777] = hero_ent
local r_mh1 = bridge.dispatch_request({{ id = 17, cmd = "move_hero", params = {{ x = 450, y = 400 }} }})
assert(r_mh1.ok and hero_ent.nav_rally.new == true and hero_ent.nav_rally.pos.x == 450, "move_hero failed")

-- Enable auto-pause and verify hero_low_hp & hero_died triggers
bridge.dispatch_request({{ id = 18, cmd = "configure_auto_pause", params = {{ enabled = true, hero_low_hp = 0.4, hero_died = true }} }})
store.paused = false
hero_ent.health.hp = 90
bridge:update(0.016)
assert(store.paused == true and bridge.tracker.last_auto_pause.reason == "hero_low_hp", "hero_low_hp auto-pause failed")

store.paused = false
hero_ent.health.hp = 0
hero_ent.health.dead = true
bridge:update(0.016)
assert(store.paused == true and bridge.tracker.last_auto_pause.reason == "hero_died", "hero_died auto-pause failed")

local r_mhd = bridge.dispatch_request({{ id = 19, cmd = "move_hero", params = {{ x = 400, y = 400 }} }})
assert((not r_mhd.ok) and r_mhd.error.code == "HERO_DEAD", "dead hero move_hero must fail")

-- 7. Deferred restart keepalive (RELEASE build: game_init() is NOT called!)
local r_rst = bridge.dispatch_request({{ id = 20, cmd = "restart_level" }})
assert(r_rst.ok and r_rst.data.deferred == true and restart_calls == 0, "restart should be deferred")
bridge:update(0.016)
assert(restart_calls == 1, "deferred restart did not execute")
assert(bridge.server == orig_server and bridge.initialized == true, "TCP server singleton not preserved across restart")
bridge:update(0.016)
assert(bridge.tracker.battle_key == "1:1:2:1", "sync_battle_tracker did not pick up restart_count=1")

return snapshot_json
"""


@unittest.skipUnless(KR1_LUA_DLL.exists() and KR1_EXE.exists(), "KR1 LuaJIT DLL not available")
class TestKR1Adapter(unittest.TestCase):
    def test_kr1_real_luajit_full_contract_and_tactics_smoke(self) -> None:
        special_menu = """
            holder_blocked_jungle = {
                [1] = { { action = "tw_unblock", action_arg = "tower_holder", place = 5 } },
            },
            special_elf = {
                [1] = {
                    { action = "tw_buy_soldier", action_arg = "soldier_elf", place = 5 },
                    { action = "tw_none", place = 6 },
                    { action = "tw_point", place = 8 },
                },
            },
        """
        special_entity = """{
            id = 20,
            template_name = "tower_elf",
            pos = { x = 620, y = 460 },
            tower = { holder_id = "2", type = "special_elf", level = 1, spent = 0, can_be_sold = false },
        }"""

        # Test 1: LUA_PATH require mode
        snap_raw = _run_luajit_script(
            KR1_LUA_DLL,
            KR1_EXE,
            _build_game_harness(
                game_id="kr1",
                version_str="kr1-desktop-6.4.46",
                adapter_path=KR1_ADAPTER,
                use_lua_path=True,
                hero_template_name="hero_gerald",
                hero_skills_lua="{}",
                special_menu_lua=special_menu,
                special_tower_entity_lua=special_entity,
                blocked_holder_type="holder_blocked_jungle",
            ),
        )
        # Test 2: direct dofile() fallback (no love2d_common on package.path)
        snap_raw_fallback = _run_luajit_script(
            KR1_LUA_DLL,
            KR1_EXE,
            _build_game_harness(
                game_id="kr1",
                version_str="kr1-desktop-6.4.46",
                adapter_path=KR1_ADAPTER,
                use_lua_path=False,
                hero_template_name="hero_gerald",
                hero_skills_lua="{}",
                special_menu_lua=special_menu,
                special_tower_entity_lua=special_entity,
                blocked_holder_type="holder_blocked_jungle",
            ),
        )

        state = json.loads(snap_raw)
        self.assertEqual(state["game"], "kr1")
        self.assertEqual(state["heroes"], [])
        self.assertEqual([a["id"] for a in state["abilities"]], ["power_1", "power_2"])
        self.assertEqual(json.loads(snap_raw_fallback)["game"], "kr1")

        # Python tactics/ upper-layer smoke (heroes=[] + 2 abilities)
        self._assert_tactics_smoke(state, expected_game="kr1")

    def _assert_tactics_smoke(self, state: dict[str, Any], *, expected_game: str) -> None:
        topo = analyze_tower_topology(state["towers"], state["paths"])
        digest = summarize_state(state, topology=topo)
        self.assertEqual(digest["game"], expected_game)
        self.assertEqual(digest["heroes"], [])
        self.assertEqual(len(digest["abilities"]), 2)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            png_path = tmp_path / f"{expected_game}_overlay.png"
            meta = render_tactical_map(state, png_path, topology=topo)
            self.assertTrue(png_path.exists())
            self.assertLessEqual(max(meta["width"], meta["height"]), 1024)
            self.assertGreater(png_path.stat().st_size, 1000)

            rec = BlackboxRecorder(data_dir=tmp_path / "runs")
            rec.record_state(state)
            rec.record_events(
                [
                    {
                        "seq": 1,
                        "type": "enemy_leaked",
                        "tick": 120,
                        "tick_ts": 4.0,
                        "wave": 1,
                        "data": {
                            "enemy_id": 100,
                            "template_name": "enemy_goblin",
                            "path_index": 1,
                            "lives_cost": 1,
                            "armor": 0,
                            "magic_armor": 0,
                            "flying": False,
                            "idle_gold": 280,
                            "ready_abilities": ["power_1"],
                        },
                    }
                ]
            )
            state_end = dict(state)
            state_end["battle"] = dict(state["battle"], game_outcome={"victory": True, "stars": 3, "lives_left": 19})
            rec.record_state(state_end)
            attr = rec.analyze()
            self.assertEqual(attr["key"]["game_id"], expected_game)
            note, note_file = update_note_from_analysis(attr, data_dir=tmp_path / "notes")
            self.assertEqual(note["key"]["game_id"], expected_game)
            expected_note_file = note_path_for(expected_game, 1, 1, 2, data_dir=tmp_path / "notes")
            self.assertEqual(note_file, expected_note_file)
            self.assertTrue(expected_note_file.exists())
            loaded = load_note(expected_game, 1, 1, 2, data_dir=tmp_path / "notes")
            self.assertEqual(loaded["key"]["game_id"], expected_game)


@unittest.skipUnless(KR2_LUA_DLL.exists() and KR2_EXE.exists(), "KR2 LuaJIT DLL not available")
class TestKR2Adapter(unittest.TestCase):
    def test_kr2_real_luajit_full_contract_and_tactics_smoke(self) -> None:
        special_menu = """
            holder_blocked_underground = {
                [1] = { { action = "tw_unblock", action_arg = "tower_holder", place = 5 } },
            },
            pirate_watchtower = {
                [1] = {
                    { action = "tw_buy_soldier", action_arg = "soldier_pirate_captain", place = 1 },
                    { action = "tw_buy_attack", action_arg = 1, place = 6 },
                    { action = "tw_buy_attack", action_arg = 2, place = 5 },
                    { action = "tw_buy_attack", action_arg = 3, place = 7 },
                    { action = "tw_point", place = 8 },
                },
            },
        """
        special_entity = """{
            id = 20,
            template_name = "tower_pirate_watchtower",
            pos = { x = 620, y = 460 },
            tower = { holder_id = "2", type = "pirate_watchtower", level = 1, spent = 0, can_be_sold = false },
        }"""

        snap_raw = _run_luajit_script(
            KR2_LUA_DLL,
            KR2_EXE,
            _build_game_harness(
                game_id="kr2",
                version_str="kr2-desktop-6.4.46",
                adapter_path=KR2_ADAPTER,
                use_lua_path=True,
                hero_template_name="hero_alric",
                hero_skills_lua='{ flurry = { level = 1 }, sandwarriors = { level = 1 } }',
                special_menu_lua=special_menu,
                special_tower_entity_lua=special_entity,
                blocked_holder_type="holder_blocked_underground",
            ),
        )
        snap_raw_fallback = _run_luajit_script(
            KR2_LUA_DLL,
            KR2_EXE,
            _build_game_harness(
                game_id="kr2",
                version_str="kr2-desktop-6.4.46",
                adapter_path=KR2_ADAPTER,
                use_lua_path=False,
                hero_template_name="hero_alric",
                hero_skills_lua='{ flurry = { level = 1 }, sandwarriors = { level = 1 } }',
                special_menu_lua=special_menu,
                special_tower_entity_lua=special_entity,
                blocked_holder_type="holder_blocked_underground",
            ),
        )

        state = json.loads(snap_raw)
        self.assertEqual(state["game"], "kr2")
        self.assertEqual(state["heroes"], [])
        self.assertEqual([a["id"] for a in state["abilities"]], ["power_1", "power_2"])
        self.assertEqual(json.loads(snap_raw_fallback)["game"], "kr2")

        # Python tactics/ upper-layer smoke (heroes=[] + 2 abilities)
        TestKR1Adapter()._assert_tactics_smoke(state, expected_game="kr2")


class TestKR1KR2LaunchWrappers(unittest.TestCase):
    def _verify_launch_cmd(self, cmd_path: Path, game_id: str) -> None:
        probe = "import json, os, sys; print(json.dumps({'lua_path': os.environ.get('LUA_PATH'), 'argv': sys.argv[1:]}))"
        res = subprocess.run(
            [str(cmd_path), sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(res.stdout.strip())
        expected_lua_path = (
            str(REPO_ROOT / "adapters" / game_id)
            + r"\?.lua;"
            + str(COMMON_DIR)
            + r"\?.lua;;"
        )
        self.assertEqual(parsed["lua_path"], expected_lua_path)
        self.assertEqual(parsed["argv"], ["-custom_script", "kr_ai_bridge", "-windowed"])

        res_empty = subprocess.run([str(cmd_path)], capture_output=True, text=True)
        self.assertNotEqual(res_empty.returncode, 0)
        self.assertIn("ERROR", res_empty.stdout + res_empty.stderr)

    def test_launch_kr1_cmd(self) -> None:
        self._verify_launch_cmd(KR1_LAUNCH_CMD, "kr1")

    def test_launch_kr2_cmd(self) -> None:
        self._verify_launch_cmd(KR2_LAUNCH_CMD, "kr2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
