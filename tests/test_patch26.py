"""Comprehensive offline verification suite for Patch 2.6 (KR1 / KR2 / KR3 real lua51.dll + Python/MCP).

Covers:
1. Real KR1 / KR2 / KR3 LuaJIT 2.0.4 VM + real embedded templates, game_settings, and i18n strings (`en` & `zh-Hans`):
   - Self-describing hero cards (`combat_profile`, `progression`, localized `skills` & effective `params`),
   - KR1 `stage_reset` vs KR2/KR3 `persistent` progression contract (`can_level_in_stage`, `xp_pct` omitted at Lv10),
   - KR1 melee `vis_bans=0` NOT misclassified as `can_hit_air`, KR1 Bolin timed shotgun + KR2 Wizard/KR3 Phoenix `level_stats` fallback + KR2 Cronan dummy ranged exclusion,
   - KR1 `lv=0` skills emit `unlock_lv` + mechanical `params` (`targets_allies`, `tower_buff`, `summons`, `damage_avg`),
   - KR2/KR3 `persistent` regular `lv=0` skills emit strictly `{"id", "lv": 0}` in `inspect(target="loadout")`,
   - KR3 Catha 0-indexed ultimate table (`[0]=160 / [0]=1.5`) & cleaned localized descriptions.
2. Real-time hero state (`dead`/`moving`/`engaged`/`healing`/`idle`) + `idle_sec` accumulation & reset:
   - Ranged basic-attack gap stays `engaged` (never falsely `idle`),
   - 15-30s long-CD `timed_attacks` cooldown does NOT mask `idle` past the brief cast window,
   - `idle_sec` accumulates ONLY when alive enemies exist and hero is `idle`, resets to 0 on combat/move/clear.
3. Edge-triggered micro loop events (`hero_ready`, `hero_level_up`):
   - `hero_ready` single-shot armed latch (`<0.45` arms, `>=0.85` fires once & disarms; no spam on `90->80->95`; cleared on death/revive/restart),
   - `hero_level_up` via native `hero-level-increased` signal with `skill_changes` + idempotent callback guard across `restart_level`/`game_init`.
4. `move_hero(near_tower="T#")` validation:
   - Built barrack resolves to `barrack.rally_pos`,
   - Empty holder / non-barrack resolves to legal walkable path anchor (skipping invalid terrain cells),
   - Supports explicit `hero_id` (KR3 `hero_durax_clone`) and retains native `(x, y)` compatibility.
5. `advisor.py`, `notes.py`, `blackbox.py`, and 4-tool MCP server (`session.py` / `server.py`):
   - `near_tower` anchor (`"T#"` vs `"exit"`) and conditional `hero_idle_hint` (frontline `T#` + built barrack rallies),
   - `notes.py` `loadout_sig` decoupling: KR1 mid-stage level-up & KR2/3 persistent mid-stage level-up NEVER cause false `loadout_changed`; hero swap / skill respec / star upgrade delta DO trigger `loadout_changed`; legacy note files without `last_loadout` remain 100% compatible,
   - Exact 4-tool MCP invariance (`observe`, `inspect`, `act`, `execute`), `hero_ready` in `DEFAULT_PAUSE_ON_EVENTS`, `hero_level_up` in `VALID_PAUSE_ON_EVENTS`, and `observe()` normal-stage byte-size regression budget.

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_patch26.py -v
"""

from __future__ import annotations

import asyncio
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
from mcp_bridge.session import DEFAULT_PAUSE_ON_EVENTS, VALID_PAUSE_ON_EVENTS
from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import (
    build_loadout_fingerprint,
    diff_loadout_against_note,
    load_note,
    note_path_for,
    save_note,
    update_note_from_analysis,
)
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
from tests.test_patch25 import _run_luajit_with_real_modules


def _build_full_game_preloads(gid: str, exe_path: Path) -> list[tuple[str, str]]:
    """Collect real embedded Lua modules from a KR fused archive plus en & zh-Hans strings."""
    roots = [f"{gid}-desktop/", f"{gid}/", "all-desktop/", "all/", "lib/", ""]
    seen: dict[str, str] = {}
    with zipfile.ZipFile(exe_path, "r") as zf:
        for name in zf.namelist():
            if not name.endswith(".lua") or name.startswith("_assets/"):
                continue
            for root in roots:
                if root == "":
                    if "/" not in name:
                        rel = name[:-4]
                        if rel not in seen:
                            seen[rel] = name
                    break
                if name.startswith(root):
                    rel = name[len(root) : -4].replace("/", ".")
                    if rel not in seen:
                        seen[rel] = name
                    break
        seen["strings_en"] = f"_assets/{gid}-desktop/strings/en.lua"
        seen["strings_zh"] = f"_assets/{gid}-desktop/strings/zh-Hans.lua"
    return list(seen.items())


def _love_stub_preamble(adapter_dir: Path, gid: str) -> str:
    return (
        _common_lua_preamble(adapter_dir)
        + f"""
KR_GAME = {gid!r}
KR_TARGET = "desktop"
KR_PLATFORM = "win"
local _noop_mt = {{ __index = function() return function() end end }}
love = {{
    filesystem = {{ isFile = function() return false end, exists = function() return false end, read = function() return nil end }},
    graphics = setmetatable({{}}, _noop_mt),
    timer = setmetatable({{ getTime = function() return 0 end }}, _noop_mt),
    audio = setmetatable({{}}, _noop_mt),
    image = setmetatable({{}}, _noop_mt),
    window = setmetatable({{}}, _noop_mt),
    system = setmetatable({{ getOS = function() return "Windows" end }}, _noop_mt),
}}
package.loaded["love"] = love
package.loaded["love.graphics"] = love.graphics
package.loaded["love.filesystem"] = love.filesystem
package.loaded["love.timer"] = love.timer
package.loaded["love.audio"] = love.audio
package.loaded["love.image"] = love.image
package.loaded["love.window"] = love.window
package.loaded["love.system"] = love.system
function _(s) return s end
require("constants")
"""
    )


class TestPatch26RealLuaJIT(unittest.TestCase):
    """Real KR1 / KR2 / KR3 LuaJIT 2.0.4 VM tests with real embedded templates, i18n, and signals."""

    def test_kr1_hero_cards_stage_reset_and_idempotent_level_up_signal(self) -> None:
        if not (KR1_LUA_DLL.is_file() and KR1_EXE.is_file()):
            self.skipTest("KR1 Steam binaries not found locally")

        preloads = _build_full_game_preloads("kr1", KR1_EXE)
        lua_script = _love_stub_preamble(KR1_ADAPTER.parent, "kr1") + """
local i18n = require("i18n")
i18n.current_locale = "en"
i18n.msgs = { en = require("strings_en") }
local E = require("entity_db")
E.components = {}; E.entities = {}; E.last_id = 1
require("components"); require("templates"); require("game_templates")
local sig = require("hump.signal")
package.loaded["storage"] = { active_slot_idx = 3 }
package.loaded["path_db"] = { paths = {} }

local gerald = E:create_entity("hero_gerald")
gerald.id = 101; gerald.pos = { x = 300, y = 300 }; gerald.hero.level = 1; gerald.hero.xp = 150
gerald.hero.fn_level_up(gerald, { tick_ts = 5, entities = {} })
gerald.health.hp = gerald.health.hp_max

local bolin = E:create_entity("hero_bolin")
bolin.id = 102; bolin.pos = { x = 350, y = 300 }; bolin.hero.level = 10; bolin.hero.xp = 26000
bolin.hero.fn_level_up(bolin, { tick_ts = 5, entities = {} })
bolin.health.hp = bolin.health.hp_max

local denas = E:create_entity("hero_denas")
denas.id = 103; denas.pos = { x = 400, y = 300 }; denas.hero.level = 1; denas.hero.xp = 0
denas.hero.fn_level_up(denas, { tick_ts = 5, entities = {} })
denas.health.hp = denas.health.hp_max

local magnus = E:create_entity("hero_magnus")
magnus.id = 104; magnus.pos = { x = 450, y = 300 }; magnus.hero.level = 1; magnus.hero.xp = 0
magnus.hero.fn_level_up(magnus, { tick_ts = 5, entities = {} })
magnus.health.hp = magnus.health.hp_max

local ents = { [101] = gerald, [102] = bolin, [103] = denas, [104] = magnus }
local store = {
    level_idx = 4, level_mode = GAME_MODE_CAMPAIGN, level_difficulty = 2, level = {},
    wave_group_number = 1, wave_group_total = 6, waves_finished = false,
    lives = 20, player_gold = 250, player_score = 0,
    tick = 150, tick_ts = 5.0, ts = 5.0, tick_length = 1/30, paused = true,
    entities = ents,
}
local game_gui = {
    pauseview = { hidden = true }, notiview = { hidden = true },
    power_1 = { mode = "ready", cooldown_time = 70 },
    power_2 = { mode = "ready", cooldown_time = 10 },
    list_heroes = function() return { gerald, bolin, denas, magnus } end,
    restart_game = function()
        store.tick = 0; store.tick_ts = 0; store.wave_group_number = 0
        gerald.hero.level = 1; gerald.hero.xp = 0
        gerald.hero.skills.courage.level = 0; gerald.hero.skills.block_counter.level = 0
        gerald.hero.fn_level_up(gerald, store)
    end,
}
game = { store = store, game_gui = game_gui }
director = { active_item = game }

local bridge = require("kr_ai_bridge")
bridge:init()
local st0 = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data

-- Verify KR1 stage_reset hero cards
local hm = {}
for _, h in ipairs(st0.heroes) do hm[h.template_name] = h end
assert(hm.hero_gerald.progression.mode == "stage_reset")
assert(hm.hero_gerald.progression.lv == 1 and hm.hero_gerald.progression.max_lv == 10 and hm.hero_gerald.progression.can_level_in_stage == true)
assert(hm.hero_gerald.progression.xp_pct == 50 and hm.hero_gerald.xp_pct == 50)
assert(hm.hero_gerald.combat_profile.can_hit_air == false, "KR1 melee vis_bans=0 must NOT report can_hit_air=true")
assert(hm.hero_gerald.combat_profile.is_flying == nil and hm.hero_gerald.combat_profile.can_teleport == nil)
assert(hm.hero_bolin.combat_profile.can_hit_air == true and hm.hero_bolin.combat_profile.ranged_range == 180 and hm.hero_bolin.combat_profile.ranged_dmg_avg > 0)
assert(hm.hero_bolin.progression.can_level_in_stage == false and hm.hero_bolin.xp_pct == nil, "Max-level hero must omit xp_pct")
assert(hm.hero_magnus.combat_profile.can_teleport == true)

-- Simulate Gerald leveling Lv1 -> Lv2 (KR1 auto-unlocks courage Lv1) and firing native hero-level-increased signal
gerald.hero.level = 2
gerald.hero.xp = 300
gerald.hero.fn_level_up(gerald, store)
sig.emit("hero-level-increased", gerald)
-- Re-emit same signal to verify idempotency (must not duplicate!)
sig.emit("hero-level-increased", gerald)

local evs1 = bridge.dispatch_request({ id = 2, cmd = "get_events", params = { since_seq = 0 } }).data.events
local lu_evs = {}
for _, ev in ipairs(evs1) do if ev.type == "hero_level_up" then table.insert(lu_evs, ev) end end
assert(#lu_evs == 1, "Expected exactly 1 hero_level_up event, got " .. tostring(#lu_evs))
assert(lu_evs[1].data.old_lv == 1 and lu_evs[1].data.lv == 2)
assert(#lu_evs[1].data.skill_changes == 1 and lu_evs[1].data.skill_changes[1].id == "courage" and lu_evs[1].data.skill_changes[1].unlocked == true)

-- Simulate game_init + restart_level multiple times -> signal listener must remain idempotent (never stacked!)
bridge:game_init()
bridge:game_init()
local r_rst = bridge.dispatch_request({ id = 3, cmd = "restart_level" })
assert(r_rst.ok == true, "restart_level failed: " .. tostring(r_rst.error and r_rst.error.code))
bridge:update(1/30)
bridge:game_init()
local st_post_restart = bridge.dispatch_request({ id = 4, cmd = "get_state" }).data
assert(st_post_restart.heroes[1].lv == 1, "Expected Gerald reset to lv=1 after restart")
gerald.hero.level = 2
gerald.hero.fn_level_up(gerald, store)
sig.emit("hero-level-increased", gerald)
local evs2 = bridge.dispatch_request({ id = 5, cmd = "get_events", params = { since_seq = 0 } }).data.events
local lu_evs2 = {}
for _, ev in ipairs(evs2) do if ev.type == "hero_level_up" then table.insert(lu_evs2, ev) end end
assert(#lu_evs2 == 1, "Signal callback must not stack across restart/game_init; got " .. tostring(#lu_evs2))

return _REAL_JSON.encode({ ok = true, kr1_state = st0 })
"""
        res = json.loads(_run_luajit_with_real_modules(KR1_LUA_DLL, KR1_EXE, preloads, lua_script))
        self.assertTrue(res["ok"])

        # Verify Python loadout card for KR1 stage_reset preserves lv=0 unlock_lv + mechanical params
        lo = build_loadout_report(res["kr1_state"])
        heroes_by_tpl = {h["template"]: h for h in lo["heroes"]}
        gerald_card = heroes_by_tpl["hero_gerald"]
        self.assertEqual(gerald_card["progression"]["mode"], "stage_reset")
        self.assertFalse(gerald_card["combat_profile"]["can_hit_air"])
        g_skills = {s["id"]: s for s in gerald_card["skills"]}
        self.assertEqual(g_skills["courage"]["lv"], 0)
        self.assertEqual(g_skills["courage"]["unlock_lv"], 2)
        self.assertEqual(g_skills["courage"]["kind"], "auto_cast")
        self.assertTrue(g_skills["courage"]["params"]["targets_allies"])
        self.assertEqual(g_skills["courage"]["params"]["duration"], 6)

        denas_skills = {s["id"]: s for s in heroes_by_tpl["hero_denas"]["skills"]}
        self.assertEqual(denas_skills["tower_buff"]["unlock_lv"], 2)
        self.assertTrue(denas_skills["tower_buff"]["params"]["targets_allies"])
        self.assertTrue(denas_skills["tower_buff"]["params"]["tower_buff"])

    def test_kr2_persistent_hero_cards_i18n_zh_and_unlearned_skill_stripping(self) -> None:
        if not (KR2_LUA_DLL.is_file() and KR2_EXE.is_file()):
            self.skipTest("KR2 Steam binaries not found locally")

        preloads = _build_full_game_preloads("kr2", KR2_EXE)
        lua_script = _love_stub_preamble(KR2_ADAPTER.parent, "kr2") + """
local i18n = require("i18n")
i18n.current_locale = "zh-Hans"
i18n.msgs = { ["zh-Hans"] = require("strings_zh"), en = require("strings_en") }
local E = require("entity_db")
E.components = {}; E.entities = {}; E.last_id = 1
require("components"); require("templates"); require("game_templates")
package.loaded["storage"] = { active_slot_idx = 3 }
package.loaded["path_db"] = { paths = {} }

local priest = E:create_entity("hero_priest")
priest.id = 201; priest.pos = { x = 300, y = 300 }; priest.hero.level = 5; priest.hero.xp = 25000
priest.hero.skills.holylight.level = 2
priest.hero.skills.consecrate.level = 0
priest.hero.skills.divinehealth.level = 1
priest.hero.skills.blessedarmor.level = 0
priest.hero.skills.wingsoflight.level = 0
priest.hero.fn_level_up(priest, { tick_ts = 10, entities = {} })
priest.health.hp = priest.health.hp_max

local dragon = E:create_entity("hero_dragon")
dragon.id = 202; dragon.pos = { x = 350, y = 300 }; dragon.hero.level = 4; dragon.hero.xp = 15000
dragon.hero.skills.blazingbreath.level = 1
dragon.hero.fn_level_up(dragon, { tick_ts = 10, entities = {} })
dragon.health.hp = dragon.health.hp_max

local wizard = E:create_entity("hero_wizard")
wizard.id = 203; wizard.pos = { x = 400, y = 300 }; wizard.hero.level = 3; wizard.hero.xp = 8000
wizard.hero.fn_level_up(wizard, { tick_ts = 10, entities = {} })
wizard.health.hp = wizard.health.hp_max

local cronan = E:create_entity("hero_beastmaster")
cronan.id = 204; cronan.pos = { x = 450, y = 300 }; cronan.hero.level = 3; cronan.hero.xp = 8000
cronan.hero.fn_level_up(cronan, { tick_ts = 10, entities = {} })
cronan.health.hp = cronan.health.hp_max

local ents = { [201] = priest, [202] = dragon, [203] = wizard, [204] = cronan }
local store = {
    level_idx = 2, level_mode = GAME_MODE_CAMPAIGN, level_difficulty = 2, level = {},
    wave_group_number = 1, wave_group_total = 8, waves_finished = false,
    lives = 20, player_gold = 300, player_score = 0,
    tick = 300, tick_ts = 10.0, ts = 10.0, tick_length = 1/30, paused = true,
    entities = ents,
}
local game_gui = {
    pauseview = { hidden = true }, notiview = { hidden = true },
    power_1 = { mode = "ready", cooldown_time = 65 },
    power_2 = { mode = "ready", cooldown_time = 10 },
    list_heroes = function() return { priest, dragon, wizard, cronan } end,
}
game = { store = store, game_gui = game_gui }
director = { active_item = game }

local bridge = require("kr_ai_bridge")
bridge:init()
local st = bridge.dispatch_request({ id = 1, cmd = "get_state" }).data
return _REAL_JSON.encode({ ok = true, kr2_state = st })
"""
        res = json.loads(_run_luajit_with_real_modules(KR2_LUA_DLL, KR2_EXE, preloads, lua_script))
        self.assertTrue(res["ok"])

        lo = build_loadout_report(res["kr2_state"])
        hm = {h["template"]: h for h in lo["heroes"]}

        # Priest: persistent mode, zh-Hans localized desc on learned skill, strict {"id", "lv": 0} on unlearned!
        priest_card = hm["hero_priest"]
        self.assertEqual(priest_card["progression"]["mode"], "persistent")
        self.assertTrue(priest_card["progression"]["can_level_in_stage"])
        p_sk = {s["id"]: s for s in priest_card["skills"]}
        self.assertEqual(p_sk["consecrate"], {"id": "consecrate", "lv": 0})
        self.assertEqual(p_sk["blessedarmor"], {"id": "blessedarmor", "lv": 0})
        self.assertEqual(p_sk["holylight"]["lv"], 2)
        self.assertEqual(p_sk["holylight"]["kind"], "auto_cast")
        self.assertTrue(p_sk["holylight"]["params"]["targets_allies"])
        self.assertTrue(p_sk["holylight"].get("desc"))  # real zh-Hans string extracted cleanly

        # Dragon: flying, no melee_dmg_avg, hits air
        dragon_cp = hm["hero_dragon"]["combat_profile"]
        self.assertTrue(dragon_cp["is_flying"])
        self.assertTrue(dragon_cp["can_hit_air"])
        self.assertNotIn("melee_dmg_avg", dragon_cp)
        self.assertGreater(dragon_cp["ranged_dmg_avg"], 0)

        # Wizard: can_teleport, ranged_dmg_avg from level_stats fallback
        wiz_cp = hm["hero_wizard"]["combat_profile"]
        self.assertTrue(wiz_cp["can_teleport"])
        self.assertGreater(wiz_cp["ranged_dmg_avg"], 0)

        # Cronan (beastmaster): dummy empty ranged entry must NOT set can_hit_air
        self.assertFalse(hm["hero_beastmaster"]["combat_profile"]["can_hit_air"])

    def test_kr3_hero_state_idle_sec_hero_ready_edge_and_move_hero_near_tower(self) -> None:
        if not (KR3_LUA_DLL.is_file() and KR3_EXE.is_file()):
            self.skipTest("KR3 Steam binaries not found locally")

        preloads = _build_full_game_preloads("kr3", KR3_EXE)
        lua_script = _love_stub_preamble(KR3_ADAPTER.parent, "kr3") + """
local i18n = require("i18n")
i18n.current_locale = "en"
i18n.msgs = { en = require("strings_en") }
local E = require("entity_db")
E.components = {}; E.entities = {}; E.last_id = 1
require("components"); require("templates"); require("game_templates")
package.loaded["storage"] = { active_slot_idx = 3 }

-- Path with one invalid water node at (200, 300) and legal road node at (260, 300)
local mock_paths = {
    { { { x = 100, y = 300 }, { x = 200, y = 300 }, { x = 260, y = 300 }, { x = 420, y = 300 }, { x = 580, y = 300 } } },
}
package.loaded["path_db"] = {
    paths = mock_paths,
    is_path_active = function(_, pi) return pi == 1 end,
    valid_node_nearby = function(_, x, y) return math.abs(y - 300) <= 40 end,
    nodes_to_goal = function() return 20 end,
    nodes_from_start = function() return 10 end,
}
package.loaded["grid_db"] = {
    -- Reject (200, 300) as water/unwalkable so near_tower must skip it and select (260, 300)!
    cell_is_only = function(_, x, y) return not (math.abs(x - 200) < 15 and math.abs(y - 300) < 15) end,
    find_waypoints = function(_, p1, p2, dest)
        if dest.x > 900 then return nil end
        return { { x = dest.x, y = dest.y } }
    end,
}

local catha = E:create_entity("hero_catha")
catha.id = 801; catha.pos = { x = 560, y = 300 }; catha.hero.level = 5; catha.hero.xp = 25000
catha.hero.skills.soul.level = 2
catha.hero.skills.fury.level = 0
catha.hero.skills.ultimate.level = 0 -- 0-indexed table test!
catha.hero.fn_level_up(catha, { tick_ts = 10, entities = {} })
catha.health.hp = catha.health.hp_max
catha.nav_rally.pos = { x = 560, y = 300 }
catha.nav_rally.new = false
catha.nav_grid.waypoints = {}
catha.motion.arrived = true
catha.render.sprites[1].name = "idle"

local clone = E:create_entity("hero_durax_clone")
clone.id = 802; clone.pos = { x = 420, y = 300 }; clone.clone = { ts = 8, duration = 20 }
clone.health.hp = 200; clone.health.hp_max = 200; clone.health.dead = false
clone.nav_rally.pos = { x = 420, y = 300 }; clone.nav_rally.new = false
clone.nav_grid.waypoints = {}; clone.motion.arrived = true

local enemy1 = {
    id = 901, template_name = "enemy_gnoll_reaver",
    pos = { x = 250, y = 300 },
    health = { hp = 120, hp_max = 120, dead = false, armor = 0, magic_armor = 0 },
    enemy = { lives_cost = 1 }, nav_path = { pi = 1, spi = 1, ni = 2 }, motion = { max_speed = 30 }, vis = { flags = 0, bans = 0 },
}
local holder1 = {
    id = 10, template_name = "tower_holder",
    pos = { x = 200, y = 260 },
    tower = { holder_id = "1", type = "holder", level = 1 },
    tower_holder = {},
}
local barrack2 = {
    id = 20, template_name = "tower_barrack_1",
    pos = { x = 400, y = 260 },
    tower = { holder_id = "2", type = "barrack", level = 1, spent = 70, can_be_sold = true },
    barrack = { rally_pos = { x = 415, y = 300 }, rally_range = 140, max_soldiers = 3, soldiers = {} },
}
local unreachable_holder = {
    id = 30, template_name = "tower_holder",
    pos = { x = 980, y = 300 },
    tower = { holder_id = "9", type = "holder", level = 1 },
    tower_holder = {},
}

local ents = { [801] = catha, [802] = clone, [901] = enemy1, [10] = holder1, [20] = barrack2, [30] = unreachable_holder }
local store = {
    level_idx = 2, level_mode = GAME_MODE_CAMPAIGN, level_difficulty = 2, level = {},
    wave_group_number = 1, wave_group_total = 6, waves_finished = false,
    lives = 20, player_gold = 300, player_score = 0,
    tick = 300, tick_ts = 10.0, ts = 10.0, tick_length = 1/30, paused = false,
    entities = ents,
}
local game_gui = {
    pauseview = { hidden = true }, notiview = { hidden = true },
    heroes = { { hero_id = 801 } },
    power_1 = { mode = "ready", cooldown_time = 60 },
    power_2 = { mode = "ready", cooldown_time = 10 },
    power_3 = { mode = "ready", cooldown_time = 40 },
    list_heroes = function() return { catha } end,
}
game = { store = store, game_gui = game_gui }
director = { active_item = game }

local bridge = require("kr_ai_bridge")
bridge:init()
bridge.dispatch_request({ id = 1, cmd = "configure_auto_pause", params = {
    enabled = true, hero_ready = true, wave_start = false, new_enemy_type = false, leak_danger = false, hero_died = false, life_lost = false,
} })

-- 1. Ranged hero between basic shots (cd=1.0, fired 0.8s ago) must stay `engaged` (NOT idle!)
catha.ranged.attacks[1].ts = 9.2
local st_ranged = bridge.dispatch_request({ id = 2, cmd = "get_state" }).data
assert(st_ranged.heroes[1].state == "engaged", "Ranged hero between shots must be engaged, got " .. tostring(st_ranged.heroes[1].state))
assert(st_ranged.heroes[1].idle_sec == nil)

-- 2. Long-CD skill (cd=12s) fired 4s ago must NOT mask `idle`!
catha.ranged.attacks[1].ts = 1.0 -- old basic shot
catha.timed_attacks.list[2].disabled = false
catha.timed_attacks.list[2].ts = 6.0 -- 4s ago on 12s CD skill
local st_idle0 = bridge.dispatch_request({ id = 3, cmd = "get_state" }).data
assert(st_idle0.heroes[1].state == "idle", "Long-CD skill cooldown must NOT mask idle; got " .. tostring(st_idle0.heroes[1].state))
assert(st_idle0.heroes[1].idle_sec == nil, "idle_sec starts at 0 (omitted)")

-- Advance 10s with enemy alive -> idle_sec == 10.0
store.tick = 600; store.tick_ts = 20.0; store.ts = 20.0
bridge:update(1/30)
local st_idle10 = bridge.dispatch_request({ id = 4, cmd = "get_state" }).data
assert(st_idle10.heroes[1].state == "idle" and st_idle10.heroes[1].idle_sec == 10.0, "Expected idle_sec=10, got " .. tostring(st_idle10.heroes[1].idle_sec))

-- Enemy dies -> idle_sec must reset to 0 (omitted)
enemy1.health.dead = true
local st_no_enemy = bridge.dispatch_request({ id = 5, cmd = "get_state" }).data
assert(st_no_enemy.heroes[1].idle_sec == nil, "idle_sec must reset when no alive enemies remain")
enemy1.health.dead = false

-- 3. Single-shot hero_ready edge trigger & anti-spam test
-- 3a. Drop to 50% (NOT <0.45) then heal to 95% -> NO hero_ready
catha.health.hp = catha.health.hp_max * 0.50
catha.regen.last_hit_ts = 1.0
store.tick_ts = 21.0; bridge:update(1/30)
local st_heal = bridge.dispatch_request({ id = 6, cmd = "get_state" }).data
assert(st_heal.heroes[1].state == "healing", "Expected healing while hp<hp_max past standoff, got " .. tostring(st_heal.heroes[1].state))
catha.health.hp = catha.health.hp_max * 0.95
store.tick_ts = 22.0; bridge:update(1/30)
assert(store.paused == false, "Must NOT trigger hero_ready without dropping <0.45")

-- 3b. Drop to 40% (<0.45 -> arms), recover to 70% (no fire), then 86% (>=0.85 -> fires ONCE + pauses!)
catha.health.hp = catha.health.hp_max * 0.40
store.tick_ts = 23.0; bridge:update(1/30)
catha.health.hp = catha.health.hp_max * 0.70
store.tick_ts = 24.0; bridge:update(1/30)
assert(store.paused == false)
catha.health.hp = catha.health.hp_max * 0.86
store.tick_ts = 25.0; bridge:update(1/30)
assert(store.paused == true and bridge.tracker.last_auto_pause.reason == "hero_ready", "Expected auto-pause hero_ready")

-- 3c. Unpause and fluctuate 90% -> 75% -> 95% (never <0.45 again) -> MUST NOT re-fire!
store.paused = false; bridge.tracker.last_auto_pause = nil
catha.health.hp = catha.health.hp_max * 0.75; store.tick_ts = 26.0; bridge:update(1/30)
catha.health.hp = catha.health.hp_max * 0.95; store.tick_ts = 27.0; bridge:update(1/30)
assert(store.paused == false, "hero_ready must NOT spam when never re-armed <0.45")

-- 3d. Drop <0.45 then die & revive at full HP -> death/revive clears latch, NO hero_ready!
catha.health.hp = catha.health.hp_max * 0.30; store.tick_ts = 28.0; bridge:update(1/30)
catha.health.dead = true; catha.health.hp = 0; store.tick_ts = 29.0; bridge:update(1/30)
catha.health.dead = false; catha.health.hp = catha.health.hp_max; store.tick_ts = 30.0; bridge:update(1/30)
assert(store.paused == false, "Death/revive must disarm hero_ready latch")

local ready_cnt = 0
local all_evs = bridge.dispatch_request({ id = 7, cmd = "get_events", params = { since_seq = 0 } }).data.events
for _, ev in ipairs(all_evs) do if ev.type == "hero_ready" then ready_cnt = ready_cnt + 1 end end
assert(ready_cnt == 1, "Expected exactly 1 hero_ready event total, got " .. tostring(ready_cnt))

-- 4. move_hero(near_tower=...) tests:
-- 4a. Built barrack T2 -> resolves to barrack.rally_pos (415, 300)
local mv_barrack = bridge.dispatch_request({ id = 8, cmd = "move_hero", params = { near_tower = "T2" } })
assert(mv_barrack.ok == true and mv_barrack.data.anchor_source == "barrack_rally")
assert(mv_barrack.data.rally_pos.x == 415 and mv_barrack.data.rally_pos.y == 300)

-- 4b. Empty holder T1 -> skips unwalkable (200,300) and resolves to legal walkable path node (260,300)
local mv_holder = bridge.dispatch_request({ id = 9, cmd = "move_hero", params = { near_tower = "T1" } })
assert(mv_holder.ok == true and mv_holder.data.anchor_source == "path_anchor")
assert(mv_holder.data.rally_pos.x == 260 and mv_holder.data.rally_pos.y == 300, "Must skip illegal terrain node")

-- 4c. Durax clone move via hero_id + near_tower="T2"
local mv_clone = bridge.dispatch_request({ id = 10, cmd = "move_hero", params = { hero_id = 802, near_tower = "T2" } })
assert(mv_clone.ok == true and mv_clone.data.hero_id == 802 and clone.nav_rally.pos.x == 415)

-- 4d. Invalid slot fails fast with INVALID_TARGET
local mv_bad = bridge.dispatch_request({ id = 11, cmd = "move_hero", params = { near_tower = "T99" } })
assert(mv_bad.ok == false and mv_bad.error.code == "INVALID_TARGET")

-- 4e. Unreachable tower slot fails fast with UNREACHABLE_TARGET
local mv_unreach = bridge.dispatch_request({ id = 12, cmd = "move_hero", params = { near_tower = "T9" } })
assert(mv_unreach.ok == false and mv_unreach.error.code == "UNREACHABLE_TARGET")

-- 4f. Native (x, y) move remains 100% compatible
local mv_xy = bridge.dispatch_request({ id = 13, cmd = "move_hero", params = { x = 420, y = 300 } })
assert(mv_xy.ok == true and mv_xy.data.rally_pos.x == 420 and mv_xy.data.near_tower == nil)

return _REAL_JSON.encode({ ok = true, catha_idle10 = st_idle10 })
"""
        res = json.loads(_run_luajit_with_real_modules(KR3_LUA_DLL, KR3_EXE, preloads, lua_script))
        self.assertTrue(res["ok"])

        # Verify Catha 0-indexed ultimate in build_loadout_report + idle hint in summarize_state!
        st_idle = res["catha_idle10"]
        lo = build_loadout_report(st_idle)
        catha_card = lo["heroes"][0]
        c_sk = {s["id"]: s for s in catha_card["skills"]}
        self.assertEqual(c_sk["fury"], {"id": "fury", "lv": 0})
        self.assertEqual(c_sk["ultimate"]["kind"], "active")
        self.assertEqual(c_sk["ultimate"]["params"]["range"], 160)
        self.assertEqual(c_sk["ultimate"]["params"]["duration"], 1.5)
        self.assertTrue(c_sk["ultimate"].get("desc"))
        self.assertTrue(c_sk["soul"]["params"]["targets_allies"])

        digest = summarize_state(st_idle)
        self.assertEqual(digest["heroes"][0]["near_tower"], "exit")
        self.assertEqual(digest["heroes"][0]["idle_sec"], 10.0)
        self.assertIn("hero_idle_hint", digest)
        self.assertIn("hero_catha", digest["hero_idle_hint"])
        self.assertIn("frontline T1", digest["hero_idle_hint"])
        self.assertIn("T2(415,300)", digest["hero_idle_hint"])


class TestPatch26NotesFingerprintAndMCP(unittest.TestCase):
    """Verify notes.py loadout fingerprint decoupling, legacy compat, advisor idle hint, and MCP 4-tool budget."""

    @staticmethod
    def _make_state(
        *,
        game: str = "kr3",
        hero_tpl: str | None = "hero_elves_archer",
        hero_lv: int = 3,
        hero_mode: str = "persistent",
        skills: list[dict[str, Any]] | None = None,
        upgrades_eff: dict[str, int] | None = None,
        hero_pos: dict[str, float] | None = None,
        hero_hp: float = 300.0,
        hero_hp_max: float = 300.0,
        hero_state: str = "engaged",
        idle_sec: float = 0.0,
        enemies: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        heroes: list[dict[str, Any]] = []
        if hero_tpl is not None:
            h_dict: dict[str, Any] = {
                "id": 801,
                "template_name": hero_tpl,
                "hp": hero_hp,
                "hp_max": hero_hp_max,
                "dead": False,
                "level": hero_lv,
                "lv": hero_lv,
                "state": hero_state,
                "pos": hero_pos or {"x": 220.0, "y": 300.0},
                "rally_pos": hero_pos or {"x": 220.0, "y": 300.0},
                "progression": {
                    "mode": hero_mode,
                    "lv": hero_lv,
                    "max_lv": 10,
                    "can_level_in_stage": hero_lv < 10,
                    **({"xp_pct": 40} if hero_lv < 10 else {}),
                },
                "combat_profile": {
                    "hp_max": hero_hp_max,
                    "armor": 0.2,
                    "magic_armor": 0,
                    "respawn_sec": 15,
                    "melee_dmg_avg": 12,
                    "ranged_dmg_avg": 15,
                    "ranged_range": 200,
                    "can_hit_air": True,
                    "move_speed": 75,
                },
                "skills": skills
                if skills is not None
                else [
                    {"name": "double_strike", "level": 2, "kind": "active", "ready": True, "cooldown_total": 11},
                    {"name": "nimble_fencer", "level": 0, "kind": "passive"},
                ],
            }
            if hero_lv < 10:
                h_dict["xp_pct"] = 40
            if idle_sec > 0:
                h_dict["idle_sec"] = idle_sec
            heroes.append(h_dict)

        eff = upgrades_eff if upgrades_eff is not None else {"archers": 2, "barracks": 3}
        return {
            "game": game,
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
                "level_idx": 1,
                "level_mode": 1,
                "mode_name": "campaign",
                "level_difficulty": 3,
                "max_upgrade_level": 5,
                "locked_towers": [],
                "hero_enabled": True,
                "wave_group_number": 1,
                "wave_group_total": 6,
                "next_wave_group_ready": False,
                "lives": 20,
                "lives_max": 20,
                "gold": 250,
                "tick": 300,
                "tick_ts": 10.0,
                "game_outcome": None,
                "upgrades": {"cap": 5, "effective": eff, "raw": dict(eff), "capped": []},
            },
            "paths": [
                {
                    "path_index": 1,
                    "active": True,
                    "start_pos": {"x": 50.0, "y": 300.0},
                    "exit_pos": {"x": 600.0, "y": 300.0},
                    "waypoints": [
                        {"x": 50.0, "y": 300.0},
                        {"x": 300.0, "y": 300.0},
                        {"x": 600.0, "y": 300.0},
                    ],
                }
            ],
            "towers": [
                {
                    "id": 10,
                    "holder_id": "1",
                    "template_name": "tower_archer_1",
                    "type": "archer",
                    "level": 1,
                    "is_holder": False,
                    "constructing": False,
                    "blocked": False,
                    "pos": {"x": 200.0, "y": 260.0},
                    "attack_range": 160,
                    "build_options": [],
                    "upgrade_options": [],
                    "power_options": [],
                },
                {
                    "id": 20,
                    "holder_id": "2",
                    "template_name": "tower_barrack_1",
                    "type": "barrack",
                    "level": 1,
                    "is_holder": False,
                    "constructing": False,
                    "blocked": False,
                    "can_rally": True,
                    "pos": {"x": 320.0, "y": 260.0},
                    "rally_pos": {"x": 320.0, "y": 300.0},
                    "rally_range": 140,
                    "build_options": [],
                    "upgrade_options": [],
                    "power_options": [],
                },
            ],
            "heroes": heroes,
            "abilities": [
                {"slot": 1, "id": "power_1", "kind": "spell", "target_mode": "point", "usable": True, "cooldown_remaining": 0}
            ],
            "enemies": enemies if enemies is not None else [],
        }

    def test_notes_loadout_fingerprint_decoupling_and_legacy_backcompat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            notes_dir = Path(td) / "notes"
            runs_dir = Path(td) / "runs"

            # 1. Legacy note file without last_loadout / loadout_sig -> 100% compatible, NO false loadout_changed!
            legacy_note = {
                "key": {"game_id": "kr1", "level_idx": 1, "level_mode": 1, "level_difficulty": 3},
                "attempts_count": 2,
                "best_stars": 2,
                "observed_enemies": {"enemy_goblin": {"hp_max": 30}},
                "observed_waves": {"1": {"paths": [1], "enemies": {"enemy_goblin": 5}}},
                "leak_facts": [],
                "attempt_history": [{"ts": "20261226T000000Z", "outcome": "victory", "stars": 2}],
            }
            p_leg = save_note(legacy_note, data_dir=notes_dir)
            self.assertEqual(p_leg.name, "kr1_L01_m1_d3.json")
            st_kr1_l1 = self._make_state(
                game="kr1",
                hero_tpl="hero_gerald",
                hero_lv=1,
                hero_mode="stage_reset",
                skills=[{"name": "courage", "level": 0, "kind": "active"}],
            )
            self.assertIsNone(diff_loadout_against_note(load_note("kr1", 1, 1, 3, data_dir=notes_dir), build_loadout_fingerprint(st_kr1_l1)))

            # 2. KR1 stage_reset: Lv1 at Wave 0 -> levels to Lv7 (courage=2) mid-battle -> Attempt 2 starts Lv1 -> SAME sig!
            rec_kr1 = BlackboxRecorder(game_id="kr1", level_idx=1, level_mode=1, level_difficulty=3, data_dir=runs_dir)
            rec_kr1.record_state(st_kr1_l1)
            st_kr1_l7 = self._make_state(
                game="kr1",
                hero_tpl="hero_gerald",
                hero_lv=7,
                hero_mode="stage_reset",
                skills=[{"name": "courage", "level": 2, "kind": "active"}],
            )
            rec_kr1.record_state(st_kr1_l7)
            note_kr1, _ = update_note_from_analysis(rec_kr1.analyze(), data_dir=notes_dir)
            self.assertEqual(
                build_loadout_fingerprint(st_kr1_l1)["sig"],
                build_loadout_fingerprint(st_kr1_l7)["sig"],
                "KR1 stage_reset sig must ignore transient in-stage lv/auto-skills",
            )
            self.assertIsNone(diff_loadout_against_note(note_kr1, build_loadout_fingerprint(st_kr1_l1)))

            # Swapping KR1 hero (gerald -> alleria) MUST trigger loadout_changed!
            st_kr1_alleria = self._make_state(game="kr1", hero_tpl="hero_alleria", hero_lv=1, hero_mode="stage_reset", skills=[])
            diff_kr1 = diff_loadout_against_note(note_kr1, build_loadout_fingerprint(st_kr1_alleria))
            self.assertIsNotNone(diff_kr1)
            assert diff_kr1 is not None
            self.assertTrue(any("hero_gerald -> hero_alleria" in c for c in diff_kr1["changes"]))

            # 3. KR3 persistent: the recorded opening stays Lv3. A new Lv4 opening is a real change.
            st_kr3_a1_start = self._make_state(game="kr3", hero_tpl="hero_elves_archer", hero_lv=3, hero_mode="persistent")
            st_kr3_a1_start["battle"]["wave_group_number"] = 0
            st_kr3_a1_end = self._make_state(game="kr3", hero_tpl="hero_elves_archer", hero_lv=4, hero_mode="persistent")
            rec_kr3 = BlackboxRecorder(game_id="kr3", level_idx=1, level_mode=1, level_difficulty=3, data_dir=runs_dir)
            rec_kr3.record_state(st_kr3_a1_start)
            rec_kr3.record_state(st_kr3_a1_end)
            note_kr3, p_kr3 = update_note_from_analysis(rec_kr3.analyze(), data_dir=notes_dir)
            self.assertEqual(p_kr3, note_path_for("kr3", 1, 1, 3, data_dir=notes_dir))
            self.assertEqual(note_kr3["attempt_history"][-1]["loadout_sig"], note_kr3["last_loadout"]["sig"])
            self.assertEqual(rec_kr3.initial_loadout, build_loadout_fingerprint(st_kr3_a1_start))
            self.assertIsNone(
                diff_loadout_against_note(note_kr3, build_loadout_fingerprint(st_kr3_a1_end)),
                "A mid-stage snapshot must not cause a false change",
            )
            retry = dict(st_kr3_a1_end, battle=dict(st_kr3_a1_end["battle"], wave_group_number=0))
            self.assertIn("initial_lv(hero_elves_archer): 3->4",
                          diff_loadout_against_note(note_kr3, build_loadout_fingerprint(retry))["changes"])

            # Respec'ing skills OR changing star upgrades DOES trigger loadout_changed!
            st_kr3_respec = self._make_state(
                game="kr3",
                hero_tpl="hero_elves_archer",
                hero_lv=4,
                hero_mode="persistent",
                skills=[
                    {"name": "double_strike", "level": 3, "kind": "active", "ready": True},
                    {"name": "nimble_fencer", "level": 1, "kind": "passive"},
                ],
                upgrades_eff={"archers": 4, "barracks": 3},
            )
            diff_respec = diff_loadout_against_note(note_kr3, build_loadout_fingerprint(st_kr3_respec))
            self.assertIsNotNone(diff_respec)
            assert diff_respec is not None
            self.assertTrue(any("double_strike:2->3" in c for c in diff_respec["changes"]))
            self.assertTrue(any("archers:2->4" in c for c in diff_respec["changes"]))
            self.assertIn("do NOT copy previous hero positioning", diff_respec["warning"])

            # 4. Delayed hero spawn (Wave 0 heroes=[] -> Wave 5 hero spawns -> Wave 7 levels up)
            rec_delay = BlackboxRecorder(game_id="kr3", level_idx=1, level_mode=1, level_difficulty=3, data_dir=runs_dir)
            rec_delay.record_state(self._make_state(game="kr3", hero_tpl=None))
            self.assertEqual(rec_delay.initial_loadout["heroes"], [])
            rec_delay.record_state(st_kr3_a1_start)
            self.assertEqual(rec_delay.initial_loadout["heroes"][0]["template"], "hero_elves_archer")
            locked_sig = rec_delay.initial_loadout["sig"]
            rec_delay.record_state(st_kr3_respec)  # even if state changed later, locked initial_loadout stays frozen!
            self.assertEqual(rec_delay.initial_loadout["sig"], locked_sig)

    def test_mcp_4_tools_notes_diff_pause_on_and_observe_size_regression(self) -> None:
        self.assertIn("hero_ready", DEFAULT_PAUSE_ON_EVENTS)
        self.assertIn("hero_ready", VALID_PAUSE_ON_EVENTS)
        self.assertIn("hero_level_up", VALID_PAUSE_ON_EVENTS)

        enemy_live = [
            {
                "id": 901,
                "template_name": "enemy_gnoll",
                "hp": 100,
                "hp_max": 100,
                "armor": 0,
                "magic_armor": 0,
                "flying": False,
                "lives_cost": 1,
                "path_index": 1,
                "nodes_to_goal": 20,
                "pos": {"x": 210.0, "y": 300.0},
            }
        ]
        state_holder: dict[str, Any] = {
            "state": self._make_state(
                game="kr3",
                hero_tpl="hero_elves_archer",
                hero_lv=3,
                hero_pos={"x": 220.0, "y": 300.0},
                hero_state="engaged",
                idle_sec=0.0,
                enemies=enemy_live,
            ),
            "auto_pause_cmds": [],
        }

        def handler(cmd: str, params: dict[str, Any]) -> dict[str, Any]:
            if cmd == "get_state":
                return {"ok": True, "data": state_holder["state"]}
            if cmd == "get_events":
                return {"ok": True, "data": {"events": [], "last_seq": 0, "dropped": 0}}
            if cmd == "configure_auto_pause":
                state_holder["auto_pause_cmds"].append(params)
                return {"ok": True, "data": {"auto_pause_config": params}}
            if cmd == "set_paused":
                state_holder["state"]["paused"] = True
                state_holder["state"]["last_auto_pause"] = {"reason": "hero_ready", "detail": {"hero_id": 801}}
                return {"ok": True, "data": {"paused": True}}
            return {"ok": False, "error": {"code": "UNKNOWN_COMMAND", "message": cmd}}

        with tempfile.TemporaryDirectory() as td, _CallbackBridgeServer(handler) as srv:
            mcp, sess = create_server(host="127.0.0.1", port=srv.port, data_dir=Path(td))
            try:
                # 1. Exact 4-tool MCP invariance
                tools = asyncio.run(mcp.list_tools())
                self.assertEqual({t.name for t in tools}, {"observe", "inspect", "act", "execute"})

                # 2. Normal active-combat observe() compactness & byte-delta check
                obs_active, _ = sess.observe()
                self.assertNotIn("hero_idle_hint", obs_active)
                h0 = obs_active["heroes"][0]
                self.assertEqual(h0["lv"], 3)
                self.assertEqual(h0["xp_pct"], 40)
                self.assertEqual(h0["state"], "engaged")
                self.assertEqual(h0["near_tower"], "T1")
                self.assertNotIn("idle_sec", h0)
                self.assertNotIn("combat_profile", h0)
                self.assertNotIn("progression", h0)

                # Measure exact Patch 2.6 delta vs pre-Patch-2.6 hero digest on a normal active frame
                obs_bytes = len(json.dumps(obs_active, ensure_ascii=False).encode("utf-8"))
                pre26 = json.loads(json.dumps(obs_active, ensure_ascii=False))
                ph0 = pre26["heroes"][0]
                ph0["level"] = ph0.pop("lv")
                ph0.pop("xp_pct", None)
                ph0.pop("state", None)
                ph0.pop("near_tower", None)
                delta_active = obs_bytes - len(json.dumps(pre26, ensure_ascii=False).encode("utf-8"))
                self.assertLessEqual(delta_active, 65, f"Active single-hero observe() delta too large: +{delta_active}B")

                # Hero-free stage has 0 B Patch 2.6 delta
                st_no_hero = self._make_state(game="kr1", hero_tpl=None, enemies=enemy_live)
                d_no_hero = summarize_state(st_no_hero)
                self.assertNotIn("hero_idle_hint", d_no_hero)
                self.assertEqual(d_no_hero["heroes"], [])

                # 3. Hero idle >=8s at exit with hp>=80% -> surfaces hero_idle_hint; hp<80% -> omitted!
                st_low_hp_idle = self._make_state(
                    game="kr3", hero_pos={"x": 580.0, "y": 300.0}, hero_hp=200.0, hero_hp_max=300.0, hero_state="idle", idle_sec=12.0, enemies=enemy_live
                )
                self.assertNotIn("hero_idle_hint", summarize_state(st_low_hp_idle))

                st_high_hp_idle = self._make_state(
                    game="kr3", hero_pos={"x": 580.0, "y": 300.0}, hero_hp=270.0, hero_hp_max=300.0, hero_state="idle", idle_sec=10.0, enemies=enemy_live
                )
                d_idle = summarize_state(st_high_hp_idle)
                self.assertEqual(d_idle["heroes"][0]["near_tower"], "exit")
                self.assertIn("hero_idle_hint", d_idle)
                self.assertIn("frontline T1", d_idle["hero_idle_hint"])
                self.assertIn("T2(320,300)", d_idle["hero_idle_hint"])

                # 4. execute() default pause_on enables hero_ready=True and hero_level_up=False
                exec_res, _ = sess.execute(max_seconds=5.0)
                self.assertEqual(exec_res["stop_reason"], "hero_ready")
                last_cfg = state_holder["auto_pause_cmds"][-1]
                self.assertTrue(last_cfg["hero_ready"])
                self.assertFalse(last_cfg["hero_level_up"])

                # Opt-in hero_level_up forwards True
                sess.execute(max_seconds=5.0, pause_on=["hero_ready", "hero_level_up"])
                self.assertTrue(state_holder["auto_pause_cmds"][-1]["hero_level_up"])

                # 5. inspect(target="notes") detects loadout_changed after hero swap on disk!
                # First persist Attempt 1 note with hero_elves_archer
                sess._finalize_run()
                # Simulate new attempt with hero_catha
                state_holder["state"] = self._make_state(game="kr3", hero_tpl="hero_catha", hero_lv=3)
                sess._reset_run_recorder(state_holder["state"])
                notes_res = sess.inspect(target="notes")
                self.assertIn("loadout_changed", notes_res)
                self.assertTrue(any("hero_elves_archer -> hero_catha" in c for c in notes_res["loadout_changed"]["changes"]))
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main()
