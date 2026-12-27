"""Comprehensive offline verification suite for Patch 2.5 (KR1/KR2/KR3 real lua51.dll + Python/MCP).

Covers:
1. Real KR1 / KR2 / KR3 LuaJIT 2.0.4 VM + REAL embedded `upgrades.lua` & `data/tower_menus_data.lua` bytecode:
   - KR1/KR2 keys (`archers`, `barracks`, `mages`, `engineers`, `rain`, `reinforcements`) vs
     KR3 keys (`archers`, `barracks`, `mages`, `rocks`, `thunder`, `reinforcements`).
   - Strict `cap` edge cases:
     * `cap == nil` -> uncapped (no clamp, no `math.min` error, `capped == []`)
     * `cap == 0` -> all effective levels clamped to `0`, all `raw > 0` keys listed in `capped`
     * `cap == 2` / `cap == 3` (Heroic / Iron) -> `effective[k] = min(raw[k], cap)`, exact `capped` list
   - Game mode enum & `lives_max` (`campaign`=20, `heroic`=1, `iron`=1, `endless`=wave_db:initial_lives() or 10),
     while keeping integer `battle.level_mode` (1/2/3/4) unchanged for `blackbox.py`/`notes.py` `m1/m2/m3` isolation.
   - Dynamic `tower_families` derivation from real `data/tower_menus_data.lua` + `locked_towers`:
     * Early-stage tier lock (L1/L2/L3 cap), mid-stage T4 branch lock (`allowed_specializations`/`locked_specializations`),
     * Iron mode multi-family ban (`tower_build_archer`, `tower_build_mage`, `tower_build_engineer`/`tower_build_rock_thrower`),
     * Null-safety when `tower_menus_data` or `upgrades` is absent.
   - Ability `upgrade_class` / `upgrade_level` / `upgrade_raw_level` wiring (`rain`/`thunder`/`reinforcements`; 2 slots KR1/KR2, 3 slots KR3).
2. Python `advisor.py` / `mcp_bridge/session.py` / `mcp_bridge/server.py`:
   - Exact 4-tool MCP invariance (`observe`, `inspect`, `act`, `execute`), zero `run_lua`.
   - `observe()` compactness & byte-delta regression check: `heroes[].skills` keeps `"lv"`, `battle.mode` readable,
     `upgrades`/`tower_families`/`lives_max`/`cd_total` omitted from hot `observe()` (near-zero byte overhead).
   - `inspect(target="loadout")` full opening dossier:
     * Challenge rules, star upgrades (`effective`/`raw`/`cap`/`capped`/`capped_details`),
     * Full hero skills including `level == 0` (`unlocked=False`) + `cd_total`/`cd_sec`,
     * Hero-free (`heroes: []`) & 2-ability-slot (KR1/KR2) compatibility,
     * `NOT_IN_BATTLE` guard outside battle,
     * `blackbox.py` / `notes.py` `m1`/`m2`/`m3` backward compatibility.

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_patch25.py -v
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_bridge.server import create_server
from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError
from tactics.notes import note_path_for, update_note_from_analysis
from tests.test_batch1 import KR3_ADAPTER, KR3_EXE, KR3_LUA_DLL
from tests.test_batch2 import _CallbackBridgeServer, _common_lua_preamble
from tests.test_kr1_kr2 import (
    KR1_ADAPTER,
    KR1_EXE,
    KR1_LUA_DLL,
    KR2_ADAPTER,
    KR2_EXE,
    KR2_LUA_DLL,
)


def _run_luajit_with_real_modules(
    dll_path: Path,
    exe_path: Path,
    preload_entries: list[tuple[str, str]],
    lua_source: str,
) -> str:
    """Execute Lua inside a game's real LuaJIT 2.0.4 VM with real embedded game bytecode preloaded."""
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
            assert lua.luaL_loadbuffer(L, json_bc, len(json_bc), b"@lib/json.lua") == 0
            assert lua.lua_pcall(L, 0, 1, 0) == 0
            lua.lua_setfield(L, LUA_GLOBALSINDEX, b"_REAL_JSON")

            for mod_name, zpath in preload_entries:
                bc = zf.read(zpath)
                assert lua.luaL_loadbuffer(L, bc, len(bc), f"@{zpath}".encode()) == 0, f"load failed: {zpath}"
                lua.lua_setfield(L, LUA_GLOBALSINDEX, b"_PRELOAD_FN")
                reg = f"package.preload[{mod_name!r}] = _PRELOAD_FN; _PRELOAD_FN = nil".encode()
                assert lua.luaL_loadbuffer(L, reg, len(reg), b"=preload_reg") == 0
                assert lua.lua_pcall(L, 0, 0, 0) == 0

        code = lua_source.encode("utf-8")
        if lua.luaL_loadbuffer(L, code, len(code), b"=patch25_test") != 0:
            n = ctypes.c_size_t()
            err = lua.lua_tolstring(L, -1, ctypes.byref(n)).decode("utf-8", errors="replace")
            raise AssertionError(f"Lua compile error: {err}")
        if lua.lua_pcall(L, 0, 1, 0) != 0:
            n = ctypes.c_size_t()
            err = lua.lua_tolstring(L, -1, ctypes.byref(n)).decode("utf-8", errors="replace")
            raise AssertionError(f"Lua runtime error: {err}")
        n = ctypes.c_size_t()
        raw = lua.lua_tolstring(L, -1, ctypes.byref(n))
        return raw.decode("utf-8") if raw else ""
    finally:
        lua.lua_close(L)


class TestPatch25RealLuaJIT(unittest.TestCase):
    """Real KR1 / KR2 / KR3 LuaJIT 2.0.4 VM tests using each game's real embedded upgrades & tower menus."""

    def _base_preloads(self, gid: str) -> list[tuple[str, str]]:
        return [
            ("constants", "all/constants.lua"),
            ("klua.macros", "lib/klua/macros.lua"),
            ("klua.table", "lib/klua/table.lua"),
            ("klua.vector", "lib/klua/vector.lua"),
            ("klua.log", "lib/klua/log.lua"),
            ("klua.string", "lib/klua/string.lua"),
            ("upgrades", f"{gid}/upgrades.lua"),
            ("data.tower_menus_data", f"{gid}/data/tower_menus_data.lua"),
        ]

    def test_kr1_real_upgrades_cap_modes_and_iron_tower_families(self) -> None:
        if not (KR1_LUA_DLL.is_file() and KR1_EXE.is_file()):
            self.skipTest("KR1 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR1_ADAPTER.parent) + """
function _(s) return s end
require("constants")
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function() return { paths = {} } end
package.preload["wave_db"] = function() return { initial_lives = function() return 12 end } end
package.preload["entity_db"] = function()
    local tpls = {
        tower_build_archer = { build_name = "tower_archer_1", tower = { price = 0 } },
        tower_build_barrack = { build_name = "tower_barrack_1", tower = { price = 0 } },
        tower_build_mage = { build_name = "tower_mage_1", tower = { price = 0 } },
        tower_build_engineer = { build_name = "tower_engineer_1", tower = { price = 0 } },
        tower_archer_1 = { tower = { type = "archer", level = 1, price = 70 } },
        tower_barrack_1 = { tower = { type = "barrack", level = 1, price = 70 } },
        tower_mage_1 = { tower = { type = "mage", level = 1, price = 100 } },
        tower_engineer_1 = { tower = { type = "engineer", level = 1, price = 125 } },
    }
    return { get_template = function(_, name) return tpls[name] end }
end

local upg = require("upgrades")
upg:set_levels({ archers = 5, barracks = 4, mages = 2, engineers = 5, rain = 3, reinforcements = 5 })

local store = {
    level_idx = 6,
    level_mode = GAME_MODE_IRON,
    level_difficulty = 2,
    level = {
        max_upgrade_level = 3,
        locked_hero = true,
        -- Real KR1 L6 Iron locked_towers verified from kr1/data/levels/level06_data.lua
        locked_towers = { "tower_build_archer", "tower_barbarian", "tower_build_mage", "tower_sorcerer", "tower_build_engineer" },
    },
    wave_group_number = 0,
    wave_group_total = 1,
    waves_finished = false,
    lives = 1,
    player_gold = 400,
    player_score = 0,
    tick = 10,
    tick_ts = 1.0,
    ts = 1.0,
    tick_length = 1/30,
    paused = true,
    entities = {},
}

local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    power_1 = { mode = "locked", cooldown_time = 70, is_disabled = function() return true end },
    power_2 = { mode = "ready", cooldown_time = 10, is_disabled = function() return false end },
    power_3 = nil,
    list_heroes = function() return {} end,
}

game = { store = store, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr1"

local bridge = require("kr_ai_bridge")
bridge:init()

-- 1. Iron mode with max_upgrade_level = 3
local st_iron = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data
assert(st_iron.battle.level_mode == 3, "level_mode int must stay 3")
assert(st_iron.battle.mode_name == "iron", "mode_name expected iron")
assert(st_iron.battle.lives_max == 1, "iron lives_max must be 1")
assert(st_iron.battle.hero_enabled == false)

local u = st_iron.battle.upgrades
assert(u ~= nil and u.cap == 3)
assert(u.raw.archers == 5 and u.effective.archers == 3)
assert(u.raw.barracks == 4 and u.effective.barracks == 3)
assert(u.raw.mages == 2 and u.effective.mages == 2)
assert(u.raw.engineers == 5 and u.effective.engineers == 3)
assert(u.raw.rain == 3 and u.effective.rain == 3)
assert(u.raw.reinforcements == 5 and u.effective.reinforcements == 3)
assert(#u.capped == 4, "Expected 4 capped keys (archers, barracks, engineers, reinforcements), got " .. tostring(#u.capped))

-- Abilities carry KR1 upgrade_class + effective/raw levels
assert(#st_iron.abilities == 2)
assert(st_iron.abilities[1].upgrade_class == "rain" and st_iron.abilities[1].upgrade_level == 3 and st_iron.abilities[1].upgrade_raw_level == 3)
assert(st_iron.abilities[2].upgrade_class == "reinforcements" and st_iron.abilities[2].upgrade_level == 3 and st_iron.abilities[2].upgrade_raw_level == 5)

-- Tower families dynamically derived from real KR1 tower_menus_data: only barrack allowed, T4 paladin allowed & barbarian locked!
local fams = {}
for _, f in ipairs(st_iron.battle.tower_families) do fams[f.family] = f end
assert(fams.archer.allowed == false and fams.archer.max_tier == 0)
assert(fams.mage.allowed == false and fams.mage.max_tier == 0)
assert(fams.engineer.allowed == false and fams.engineer.max_tier == 0)
assert(fams.barrack.allowed == true and fams.barrack.max_tier == 4)
assert(#fams.barrack.allowed_specializations == 1 and fams.barrack.allowed_specializations[1] == "tower_paladin")
assert(#fams.barrack.locked_specializations == 1 and fams.barrack.locked_specializations[1] == "tower_barbarian")

-- 2. Cap == 0 edge case: everything clamped to 0, all raw>0 in capped
store.level.max_upgrade_level = 0
upg.max_level = 0
local st_zero = bridge.dispatch_request({ id = 2, cmd = "get_state" }).data
assert(st_zero.battle.upgrades.cap == 0)
assert(st_zero.battle.upgrades.effective.archers == 0 and st_zero.battle.upgrades.raw.archers == 5)
assert(st_zero.battle.upgrades.effective.reinforcements == 0 and st_zero.battle.upgrades.raw.reinforcements == 5)
assert(#st_zero.battle.upgrades.capped == 6, "All 6 non-zero keys must be capped when cap==0")
assert(st_zero.abilities[2].upgrade_level == 0 and st_zero.abilities[2].upgrade_raw_level == 5)

-- 3. Cap == nil edge case (uncapped Endless): no math.min error, effective == raw, capped == []
store.level_mode = GAME_MODE_ENDLESS
store.level.max_upgrade_level = nil
upg.max_level = nil
local st_nil = bridge.dispatch_request({ id = 3, cmd = "get_state" }).data
assert(st_nil.battle.mode_name == "endless" and st_nil.battle.lives_max == 12)
assert(st_nil.battle.upgrades.cap == nil)
assert(st_nil.battle.upgrades.effective.archers == 5 and st_nil.battle.upgrades.effective.rain == 3)
assert(#st_nil.battle.upgrades.capped == 0)

return _REAL_JSON.encode({ ok = true, iron_state = st_iron })
"""
        raw = _run_luajit_with_real_modules(KR1_LUA_DLL, KR1_EXE, self._base_preloads("kr1"), lua_script)
        res = json.loads(raw)
        self.assertTrue(res["ok"])

        # Feed real KR1 Iron snapshot into Python build_loadout_report & summarize_state!
        iron_state = res["iron_state"]
        loadout = build_loadout_report(iron_state)
        self.assertEqual(loadout["rules"]["mode"], 3)
        self.assertEqual(loadout["rules"]["mode_name"], "iron")
        self.assertEqual(loadout["rules"]["lives_max"], 1)
        self.assertEqual(loadout["rules"]["allowed_tower_families"], ["barrack"])
        self.assertEqual(loadout["rules"]["disabled_tower_families"], ["archer", "mage", "engineer"])
        self.assertEqual(loadout["upgrades"]["cap"], 3)
        self.assertEqual(loadout["upgrades"]["effective"]["engineers"], 3)
        self.assertEqual(loadout["upgrades"]["raw"]["engineers"], 5)
        self.assertEqual(len(loadout["upgrades"]["capped_details"]), 4)
        self.assertEqual(loadout["heroes"], [])
        self.assertEqual(len(loadout["abilities"]), 2)
        self.assertEqual(loadout["abilities"][0]["upgrade_class"], "rain")
        self.assertEqual(loadout["abilities"][1]["upgrade_level"], 3)
        self.assertEqual(loadout["abilities"][1]["upgrade_raw_level"], 5)

    def test_kr2_real_upgrades_heroic_cap_and_tier_locks(self) -> None:
        if not (KR2_LUA_DLL.is_file() and KR2_EXE.is_file()):
            self.skipTest("KR2 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR2_ADAPTER.parent) + """
function _(s) return s end
require("constants")
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function() return { paths = {} } end
package.preload["entity_db"] = function()
    local tpls = {
        tower_build_archer = { build_name = "tower_archer_1" },
        tower_build_barrack = { build_name = "tower_barrack_1" },
        tower_build_mage = { build_name = "tower_mage_1" },
        tower_build_engineer = { build_name = "tower_engineer_1" },
        tower_archer_1 = { tower = { type = "archer", level = 1 } },
        tower_barrack_1 = { tower = { type = "barrack", level = 1 } },
        tower_mage_1 = { tower = { type = "mage", level = 1 } },
        tower_engineer_1 = { tower = { type = "engineer", level = 1 } },
    }
    return { get_template = function(_, name) return tpls[name] end }
end

local upg = require("upgrades")
upg:set_levels({ archers = 5, barracks = 1, mages = 3, engineers = 4, rain = 5, reinforcements = 2 })

local store = {
    level_idx = 1,
    level_mode = GAME_MODE_HEROIC,
    level_difficulty = 3,
    level = {
        max_upgrade_level = 1,
        locked_hero = true,
        -- Real KR2 L1 Heroic locked_towers (L2 locked on all 4 families)
        locked_towers = { "tower_archer_2", "tower_barrack_2", "tower_engineer_2", "tower_mage_2" },
    },
    wave_group_number = 0,
    wave_group_total = 6,
    waves_finished = false,
    lives = 1,
    player_gold = 350,
    player_score = 0,
    tick = 5,
    tick_ts = 0.5,
    ts = 0.5,
    tick_length = 1/30,
    paused = true,
    entities = {},
}
local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    power_1 = { mode = "ready", cooldown_time = 65, is_disabled = function() return false end },
    power_2 = { mode = "ready", cooldown_time = 10, is_disabled = function() return false end },
    power_3 = nil,
    list_heroes = function() return {} end,
}
game = { store = store, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr2"

local bridge = require("kr_ai_bridge")
bridge:init()

local st = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data
assert(st.battle.level_mode == 2 and st.battle.mode_name == "heroic" and st.battle.lives_max == 1)
assert(st.battle.upgrades.cap == 1)
assert(st.battle.upgrades.effective.archers == 1 and st.battle.upgrades.raw.archers == 5)
assert(st.battle.upgrades.effective.barracks == 1 and st.battle.upgrades.raw.barracks == 1)
assert(st.battle.upgrades.effective.rain == 1 and st.battle.upgrades.raw.rain == 5)
assert(st.abilities[1].upgrade_class == "rain" and st.abilities[1].upgrade_level == 1)
assert(st.abilities[2].upgrade_class == "reinforcements" and st.abilities[2].upgrade_level == 1)

-- All 4 base families allowed, but max_tier == 1 due to L2 locks!
for _, f in ipairs(st.battle.tower_families) do
    assert(f.allowed == true and f.max_tier == 1, "Expected allowed=true max_tier=1 for " .. tostring(f.family))
end

return _REAL_JSON.encode({ ok = true, kr2_verified = true })
"""
        res = json.loads(
            _run_luajit_with_real_modules(KR2_LUA_DLL, KR2_EXE, self._base_preloads("kr2"), lua_script)
        )
        self.assertTrue(res["ok"] and res["kr2_verified"])

    def test_kr3_real_rocks_thunder_keys_hero_skills_and_t3_t4_locks(self) -> None:
        if not (KR3_LUA_DLL.is_file() and KR3_EXE.is_file()):
            self.skipTest("KR3 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR3_ADAPTER.parent) + """
function _(s) return s end
require("constants")
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function() return { paths = {} } end
package.preload["entity_db"] = function()
    local tpls = {
        tower_build_archer = { build_name = "tower_archer_1" },
        tower_build_barrack = { build_name = "tower_barrack_1" },
        tower_build_mage = { build_name = "tower_mage_1" },
        tower_build_rock_thrower = { build_name = "tower_rock_thrower_1" },
        tower_archer_1 = { tower = { type = "archer", level = 1 } },
        tower_barrack_1 = { tower = { type = "barrack", level = 1 } },
        tower_mage_1 = { tower = { type = "mage", level = 1 } },
        tower_rock_thrower_1 = { tower = { type = "rock_thrower", level = 1 } },
    }
    return { get_template = function(_, name) return tpls[name] end }
end

local upg = require("upgrades")
-- Verified KR3 keys: archers, barracks, mages, rocks (NOT stones!), thunder, reinforcements
upg:set_levels({ archers = 2, barracks = 5, mages = 4, rocks = 5, thunder = 5, reinforcements = 4 })

local hero_eridan = {
    id = 801, template_name = "hero_elves_archer", pos = { x = 300, y = 300 },
    hero = {
        level = 7, xp = 25000,
        skills = {
            double_strike = { level = 3 },
            multishot = { level = 2 },
            nimble_fencer = { level = 0 }, -- unlearned passive (level 0!)
            porcupine = { level = 1 },     -- learned passive
            ultimate = { level = 2, controller_name = "hero_elves_archer_ultimate" },
        },
    },
    timed_attacks = { list = { { animation = "multishot", cooldown = 14, ts = 2.0 } } },
    melee = { attacks = { { animation = "double_strike", cooldown = 8, ts = 0.0 } } },
    health = { hp = 360, hp_max = 360, dead = false },
    nav_rally = { pos = { x = 300, y = 300 } },
}

local store = {
    level_idx = 3,
    level_mode = GAME_MODE_IRON,
    level_difficulty = 2,
    level = {
        max_upgrade_level = 2,
        locked_hero = false,
        -- Real KR3 L3 Iron locked_towers verified from kr3/data/levels/level03_data.lua
        locked_towers = { "tower_build_archer", "tower_blade", "tower_forest", "tower_build_mage", "tower_druid", "tower_entwood" },
    },
    wave_group_number = 1,
    wave_group_total = 1,
    waves_finished = false,
    lives = 1,
    player_gold = 600,
    player_score = 0,
    tick = 300,
    tick_ts = 10.0,
    ts = 10.0,
    tick_length = 1/30,
    paused = true,
    entities = { [801] = hero_eridan },
}

local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    heroes = { { hero_id = 801 } },
    power_1 = { mode = "ready", cooldown_time = 60, is_disabled = function() return false end },
    power_2 = { mode = "ready", cooldown_time = 10, is_disabled = function() return false end },
    power_3 = { mode = "cooldown", cooldown_time = 40, cooldown_view = { start_ts = 0.0 }, is_disabled = function() return false end },
    list_heroes = function() return { hero_eridan } end,
}

game = { store = store, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr3"

local bridge = require("kr_ai_bridge")
bridge:init()

local st = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data
assert(st.battle.mode_name == "iron" and st.battle.lives_max == 1)
assert(st.battle.upgrades.cap == 2)
assert(st.battle.upgrades.raw.rocks == 5 and st.battle.upgrades.effective.rocks == 2)
assert(st.battle.upgrades.raw.thunder == 5 and st.battle.upgrades.effective.thunder == 2)
assert(st.battle.upgrades.raw.archers == 2 and st.battle.upgrades.effective.archers == 2)
assert(st.battle.upgrades.raw.stones == nil, "KR3 key must be rocks, not stones")

-- Abilities: power_1 -> thunder, power_2 -> reinforcements, power_3 -> hero_ultimate (no star upgrade_class)
assert(#st.abilities == 3)
assert(st.abilities[1].upgrade_class == "thunder" and st.abilities[1].upgrade_level == 2 and st.abilities[1].upgrade_raw_level == 5)
assert(st.abilities[2].upgrade_class == "reinforcements" and st.abilities[2].upgrade_level == 2 and st.abilities[2].upgrade_raw_level == 4)
assert(st.abilities[3].upgrade_class == nil)

-- Tower families on KR3 L3 Iron: archer & mage disabled; barrack & rock_thrower allowed up to T3 (T4 locked!)
local fm = {}
for _, f in ipairs(st.battle.tower_families) do fm[f.family] = f end
assert(fm.archer.allowed == false and fm.archer.max_tier == 0)
assert(fm.mage.allowed == false and fm.mage.max_tier == 0)
assert(fm.barrack.allowed == true and fm.barrack.max_tier == 3)
assert(fm.rock_thrower.allowed == true and fm.rock_thrower.max_tier == 3)
assert(#fm.rock_thrower.locked_specializations == 2)

return _REAL_JSON.encode({ ok = true, kr3_state = st })
"""
        res = json.loads(
            _run_luajit_with_real_modules(KR3_LUA_DLL, KR3_EXE, self._base_preloads("kr3"), lua_script)
        )
        self.assertTrue(res["ok"])
        kr3_state = res["kr3_state"]

        # Verify hot observe() retains compact `lv` on learned skills, omits lv0 skill & omits upgrades/tower_families
        digest = summarize_state(kr3_state)
        self.assertEqual(digest["battle"]["mode"], "iron")
        self.assertNotIn("upgrades", digest["battle"])
        self.assertNotIn("tower_families", digest["battle"])
        self.assertNotIn("lives_max", digest["battle"])
        skills_hot = {s["id"]: s for s in digest["heroes"][0]["skills"]}
        self.assertNotIn("nimble_fencer", skills_hot)  # lv0 omitted in hot observe()
        self.assertEqual(skills_hot["double_strike"]["lv"], 3)
        self.assertEqual(skills_hot["multishot"]["lv"], 2)
        self.assertEqual(skills_hot["porcupine"], {"id": "porcupine", "kind": "passive", "lv": 1})
        self.assertEqual(skills_hot["ultimate"]["lv"], 2)

        # Verify cold loadout dossier includes ALL skills (including lv0 nimble_fencer!) + cd_total + KR3 rocks/thunder
        loadout = build_loadout_report(kr3_state)
        self.assertEqual(loadout["rules"]["allowed_tower_families"], ["barrack", "rock_thrower"])
        self.assertEqual(loadout["rules"]["disabled_tower_families"], ["archer", "mage"])
        self.assertEqual(loadout["upgrades"]["effective"]["rocks"], 2)
        self.assertEqual(loadout["upgrades"]["raw"]["rocks"], 5)
        self.assertEqual(loadout["upgrades"]["effective"]["thunder"], 2)
        self.assertIn("rocks", loadout["upgrades"]["capped"])
        self.assertIn("thunder", loadout["upgrades"]["capped"])
        self.assertNotIn("archers", loadout["upgrades"]["capped"])

        skills_cold = {s["id"]: s for s in loadout["heroes"][0]["skills"]}
        self.assertIn("nimble_fencer", skills_cold)
        self.assertEqual(skills_cold["nimble_fencer"], {"id": "nimble_fencer", "lv": 0})
        self.assertEqual(skills_cold["multishot"]["cd_total"], 14)
        self.assertEqual(skills_cold["multishot"]["cd_sec"], 6)
        self.assertEqual(skills_cold["ultimate"]["cd_total"], 40)
        self.assertEqual(skills_cold["ultimate"]["cd_sec"], 30)


class TestPatch25MCPCompactnessAndBackcompat(unittest.TestCase):
    """Verify MCP 4-tool invariance, inspect(target='loadout'), observe() size budget, and notes m1/m2/m3 compat."""

    def test_mcp_inspect_loadout_and_observe_size_regression(self) -> None:
        mock_state: dict[str, Any] = {
            "game": "kr3",
            "screen": "game",
            "in_battle": True,
            "active_slot_idx": 3,
            "paused": True,
            "pause_menu_open": False,
            "notification_open": False,
            "gui_hidden": False,
            "event_seq": 0,
            "last_auto_pause": None,
            "battle": {
                "level_idx": 2,
                "level_mode": 1,
                "mode_name": "campaign",
                "level_difficulty": 2,
                "max_upgrade_level": 5,
                "locked_towers": [],
                "hero_enabled": True,
                "wave_group_number": 1,
                "wave_group_total": 7,
                "next_wave_group_ready": False,
                "lives": 20,
                "lives_max": 20,
                "gold": 280,
                "tick": 120,
                "tick_ts": 4.0,
                "game_outcome": None,
                "upgrades": {
                    "cap": 5,
                    "order": ["archers", "barracks", "mages", "rocks", "thunder", "reinforcements"],
                    "raw": {"archers": 2, "barracks": 5, "mages": 4, "rocks": 5, "thunder": 5, "reinforcements": 4},
                    "effective": {"archers": 2, "barracks": 5, "mages": 4, "rocks": 5, "thunder": 5, "reinforcements": 4},
                    "capped": [],
                },
                "tower_families": [
                    {"family": "archer", "allowed": True, "max_tier": 2},
                    {"family": "barrack", "allowed": True, "max_tier": 2},
                    {"family": "mage", "allowed": True, "max_tier": 2},
                    {"family": "rock_thrower", "allowed": True, "max_tier": 2},
                ],
            },
            "paths": [{"path_index": 1, "active": True, "waypoints": [{"x": 0, "y": 300}, {"x": 600, "y": 300}]}],
            "towers": [
                {
                    "id": 10,
                    "holder_id": "1",
                    "template_name": "tower_holder",
                    "type": "holder",
                    "level": 1,
                    "is_holder": True,
                    "constructing": False,
                    "blocked": False,
                    "pos": {"x": 200, "y": 260},
                    "build_options": [{"template": "tower_build_archer", "target_template": "tower_archer_1", "price": 70, "affordable": True}],
                    "upgrade_options": [],
                    "power_options": [],
                }
            ],
            "heroes": [
                {
                    "id": 801,
                    "template_name": "hero_elves_archer",
                    "hp": 300,
                    "hp_max": 300,
                    "dead": False,
                    "level": 3,
                    "xp": 1500,
                    "pos": {"x": 250, "y": 300},
                    "rally_pos": {"x": 250, "y": 300},
                    "skills": [
                        {"name": "double_strike", "level": 2, "kind": "active", "ready": True, "cooldown_total": 8, "cooldown_remaining": 0},
                        {"name": "nimble_fencer", "level": 0, "kind": "passive"},
                        {"name": "ultimate", "level": 1, "kind": "ultimate", "ready": True, "cooldown_total": 40, "cooldown_remaining": 0, "controller_name": "hero_elves_archer_ultimate"},
                    ],
                }
            ],
            "abilities": [
                {"slot": 1, "id": "power_1", "kind": "spell", "target_mode": "point", "usable": True, "cooldown_total": 60, "cooldown_remaining": 0, "upgrade_class": "thunder", "upgrade_level": 5, "upgrade_raw_level": 5},
                {"slot": 2, "id": "power_2", "kind": "reinforcements", "target_mode": "point", "usable": True, "cooldown_total": 10, "cooldown_remaining": 0, "upgrade_class": "reinforcements", "upgrade_level": 4, "upgrade_raw_level": 4},
                {"slot": 3, "id": "power_3", "kind": "hero_ultimate", "target_mode": "point", "usable": True, "cooldown_total": 40, "cooldown_remaining": 0, "controller_name": "hero_elves_archer_ultimate"},
            ],
            "enemies": [],
        }

        def handler(cmd: str, params: dict[str, Any]) -> dict[str, Any]:
            if cmd == "get_state":
                return {"ok": True, "data": mock_state}
            if cmd == "get_events":
                return {"ok": True, "data": {"events": [], "last_seq": 0, "dropped": 0}}
            return {"ok": False, "error": {"code": "UNKNOWN_COMMAND", "message": cmd}}

        with tempfile.TemporaryDirectory() as td, _CallbackBridgeServer(handler) as srv:
            mcp, sess = create_server(host="127.0.0.1", port=srv.port, data_dir=Path(td))
            try:
                # 1. Strict 4-tool MCP invariant
                tools = asyncio.run(mcp.list_tools())
                self.assertEqual({t.name for t in tools}, {"observe", "inspect", "act", "execute"})

                # 2. observe() compactness & byte-delta regression against pre-Patch-2.5 baseline shape
                obs, _ = sess.observe()
                self.assertEqual(obs["battle"]["mode"], "campaign")
                self.assertNotIn("upgrades", obs["battle"])
                self.assertNotIn("tower_families", obs["battle"])
                self.assertNotIn("lives_max", obs["battle"])
                for ab in obs["abilities"]:
                    self.assertNotIn("cd_total", ab)
                    self.assertNotIn("upgrade_class", ab)
                    self.assertNotIn("upgrade_level", ab)

                # Simulate pre-Patch-2.5 observe JSON (mode=1 and skills without lv) and verify delta <= 50 bytes
                obs_json = json.dumps(obs, ensure_ascii=False)
                pre_patch = json.loads(obs_json)
                pre_patch["battle"]["mode"] = 1
                for sk in pre_patch["heroes"][0]["skills"]:
                    sk.pop("lv", None)
                delta_bytes = len(obs_json.encode("utf-8")) - len(json.dumps(pre_patch, ensure_ascii=False).encode("utf-8"))
                self.assertGreater(delta_bytes, 0)
                self.assertLessEqual(delta_bytes, 45, f"observe() byte delta too large: +{delta_bytes}B")

                # 3. inspect(target="loadout") returns complete static dossier
                lo = sess.inspect(target="loadout")
                self.assertEqual(lo["target"], "loadout")
                self.assertEqual(lo["rules"]["mode"], 1)
                self.assertEqual(lo["rules"]["mode_name"], "campaign")
                self.assertEqual(lo["rules"]["lives_max"], 20)
                self.assertEqual(lo["rules"]["allowed_tower_families"], ["archer", "barrack", "mage", "rock_thrower"])
                self.assertEqual(lo["upgrades"]["effective"]["rocks"], 5)
                self.assertEqual(lo["upgrades"]["capped"], [])
                self.assertEqual(len(lo["heroes"][0]["skills"]), 3)  # includes lv0 nimble_fencer
                self.assertEqual(lo["abilities"][0]["cd_total"], 60)
                self.assertEqual(lo["abilities"][0]["upgrade_class"], "thunder")

                # 4. Blackbox + Notes remain 100% m1/m2/m3 dimension-isolated using integer level_mode
                rec = BlackboxRecorder(data_dir=Path(td) / "runs")
                rec.record_state(mock_state)
                analysis = rec.analyze()
                self.assertEqual(analysis["key"]["level_mode"], 1)
                _, note_file = update_note_from_analysis(analysis, data_dir=Path(td) / "notes")
                self.assertEqual(note_file, note_path_for("kr3", 2, 1, 2, data_dir=Path(td) / "notes"))
                self.assertTrue(note_file.name.endswith("_m1_d2.json"))

                # 5. inspect(target="loadout") outside battle raises NOT_IN_BATTLE
                mock_state["in_battle"] = False
                mock_state["battle"] = None
                with self.assertRaises(BridgeCommandError) as ctx:
                    sess.inspect(target="loadout")
                self.assertEqual(ctx.exception.code, "NOT_IN_BATTLE")
            finally:
                sess.close()

    def test_null_safety_when_upgrades_and_tower_menus_absent(self) -> None:
        if not (KR1_LUA_DLL.is_file() and KR1_EXE.is_file()):
            self.skipTest("KR1 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR1_ADAPTER.parent) + """
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function() return { paths = {} } end
-- Intentionally omit `upgrades` and `data.tower_menus_data`
local store = {
    level_idx = 1,
    level_mode = GAME_MODE_CAMPAIGN,
    level_difficulty = 2,
    level = { locked_towers = {} },
    wave_group_number = 0,
    wave_group_total = 6,
    waves_finished = false,
    lives = 20,
    player_gold = 250,
    player_score = 0,
    tick = 1,
    tick_ts = 0.1,
    ts = 0.1,
    tick_length = 1/30,
    paused = true,
    entities = {},
}
local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    power_1 = { mode = "locked", cooldown_time = 80, is_disabled = function() return true end },
    power_2 = { mode = "locked", cooldown_time = 10, is_disabled = function() return true end },
    list_heroes = function() return {} end,
}
game = { store = store, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr1"

local bridge = require("kr_ai_bridge")
bridge:init()
local st = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data
assert(st.battle.mode_name == "campaign" and st.battle.lives_max == 20)
assert(st.battle.upgrades == nil, "upgrades must be omitted cleanly when unavailable")
assert(st.battle.tower_families == nil, "tower_families must be omitted cleanly when tower_menus_data absent")
return _REAL_JSON.encode({ ok = true, state = st })
"""
        res = json.loads(_run_luajit_with_real_modules(KR1_LUA_DLL, KR1_EXE, [], lua_script))
        self.assertTrue(res["ok"])
        lo = build_loadout_report(res["state"])
        self.assertEqual(lo["rules"]["mode_name"], "campaign")
        self.assertEqual(lo["rules"]["lives_max"], 20)
        self.assertNotIn("tower_families", lo["rules"])
        self.assertEqual(lo["upgrades"], {"cap": None, "effective": {}, "raw": {}, "capped": []})
        self.assertEqual(lo["heroes"], [])
        self.assertEqual(len(lo["abilities"]), 2)


if __name__ == "__main__":
    unittest.main()
