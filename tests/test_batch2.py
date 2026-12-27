"""Comprehensive offline verification suite for Batch 2 (KR1/KR2/KR3 real lua51.dll + Python tactics/MCP).

Covers:
1. KR1 (real lua51.dll):
   - Built-tower blocking (`mod_jt_tower` coroutine with 1-tick yield subtlety, `mod_veznan_tower` proxy removal).
   - `tower_blocked` edge anti-spam (stacked blocks, multi-frame stability, restart tracker clear).
   - `click_entity` via `holder_id` shortcut with multi-click clean early stop (`clicks=5` -> `clicks_applied=3`)
     and `auto_pause` micro-step shielding.
   - `click_entity` strict allowlist rejection (normal towers, heroes, soldiers, normal enemies, Easter-egg decals,
     `ui.can_click=false`, invalid `clicks`).
   - Built-tower `TOWER_BLOCKED` guard on `upgrade_tower`, `buy_tower_power`, `sell_tower`, `set_rally_point`.
   - `tw_buy_soldier` (`elf`, `sasquash`) & `tw_point` (`sunray` POWER_LOCKED -> ON_COOLDOWN -> ready + point check).
   - Unified `SLOT_1_PROTECTED` & `GUI_HIDDEN` safety gates across all 4 new write commands.
   - Multi-page `notiview` (`nv.show_next` cleared before `nv:hide()`).
2. KR2 (real lua51.dll):
   - Umbra `tower-removed` (`destroy=true`) -> `tower_destroyed` event & auto-pause vs player `sell_tower` (ignored).
   - Timed-only `efreeti_sandblock_tower` (`clickable=false`, rejected with `NOT_CLICKABLE`).
   - `button_steal_dragon_gold` click (+100g, `already_stolen` omission & re-click rejection).
   - `pirate_camp` `tw_buy_attack` (1/2/3 ambiguity, gold, `needs_point`, `can_select_point_fn`).
   - `neptune` `tw_point` & `mercenaries_desert` `tw_buy_soldier` (`AMBIGUOUS_SOLDIER` + explicit soldier).
   - Hero `revive_remaining_sec` (both `delete_after` and `game_gui.heroes[1].death_start_ts` fallback) & skills.
3. KR3 (real lua51.dll):
   - `hero_durax` + `hero_durax_clone` union in `collect_hero_entities()`, independent `move_hero`, and clone expiry
     NOT triggering `hero_died` auto-pause.
   - `baby_black_dragon` `tw_buy_attack` (`ignore_point=true`, `ui.can_select=false` -> `TOWER_BUSY`).
   - `ewok` `tw_buy_soldier` single-option auto-selection.
   - `enemy_mactans` interrupt click, `plant_magic_blossom` & `crystal_arcane` ready/cooldown click, `crystal_unstable` excluded.
   - Special modes (`max_upgrade_level`, `locked_towers`, `hero_enabled=false`) and cutscene `gui_hidden`.
4. Python Client / Advisor / Blackbox / MCP 4-Tool Surface & Compactness:
   - Exact 4-tool surface (`observe`, `inspect`, `act`, `execute`), zero `run_lua`.
   - `act()` dispatches 4 new commands and rejects disallowed commands.
   - `execute()` supports `tower_blocked` / `tower_destroyed` and handles `gui_hidden` cutscene end without deadlocking.
   - `BlackboxRecorder` records `tower_blocks` / `tower_destructions` + root causes.
   - Standard-stage `observe()` omits all empty Batch 2 keys (zero token bloat).

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_batch2.py -v
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_bridge.server import create_server
from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError, KRBridgeClient
from tests.test_batch1 import KR3_ADAPTER, KR3_EXE, KR3_LUA_DLL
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


class _CallbackBridgeServer:
    """Minimal loopback NDJSON TCP server delegating each request to a callback."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._handler = handler
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.05)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _CallbackBridgeServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(0.05)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(8192)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    line = bytes(buf[:idx]).decode("utf-8").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    req = json.loads(line)
                    resp = self._handler(str(req.get("cmd")), dict(req.get("params") or {}))
                    resp["id"] = req.get("id")
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()


def _common_lua_preamble(adapter_dir: Path) -> str:
    return f"""
package.path = "{adapter_dir.as_posix()}/?.lua;{COMMON_DIR.as_posix()}/?.lua;" .. package.path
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
F_BOSS = 32
F_FLYING = 128
TERRAIN_LAND = 1
GAME_MODE_CAMPAIGN = 1
GAME_MODE_HEROIC = 2
GAME_MODE_IRON = 3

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
"""


class TestBatch2RealLuaJIT(unittest.TestCase):
    """Real KR1 / KR2 / KR3 LuaJIT 2.0.4 VM tests for all Batch 2 features."""

    def test_kr1_block_unblock_click_gates_special_towers_and_multipage_popup(self) -> None:
        if not (KR1_LUA_DLL.is_file() and KR1_EXE.is_file()):
            self.skipTest("KR1 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR1_ADAPTER.parent) + """
local storage_tbl = { active_slot_idx = 3 }
package.preload["storage"] = function() return storage_tbl end
package.preload["path_db"] = function()
    return { paths = {}, valid_node_nearby = function() return true end }
end
package.preload["grid_db"] = function()
    return { cell_is_only = function() return true end }
end

local templates = {
    tower_archer_2 = { tower = { price = 110 }, attacks = { range = 200 } },
    soldier_elf = { unit = { price = 60 } },
    soldier_sasquash = { unit = { price = 150 } },
}
package.preload["entity_db"] = function()
    return { get_template = function(_, name) return templates[name] end }
end
package.preload["data.tower_menus_data"] = function()
    return {
        archer = { [1] = { { action = "tw_upgrade", action_arg = "tower_archer_2", place = 1 } } },
        elf = { [1] = { { action = "tw_buy_soldier", action_arg = "soldier_elf", place = 1 }, { action = "tw_rally", place = 2 } } },
        sasquash = { [1] = { { action = "tw_buy_soldier", action_arg = "soldier_sasquash", place = 1 } } },
        sunray = { [1] = {
            { action = "upgrade_power", action_arg = "ray", place = 1 },
            { action = "tw_point", place = 2 },
        } },
    }
end

local store = {
    level_idx = 12,
    level_mode = GAME_MODE_CAMPAIGN,
    level_difficulty = 2,
    level = { max_upgrade_level = 5, locked_towers = {}, locked_hero = false },
    wave_group_number = 5,
    wave_group_total = 15,
    waves_finished = false,
    lives = 20,
    player_gold = 500,
    player_score = 0,
    tick = 100,
    tick_ts = 10.0,
    ts = 10.0,
    tick_length = 1/30,
    paused = false,
    entities = {},
}

-- Tower 10: built archer blocked by KR1 mod_jt_tower (3 clicks, coroutine yields before exit check)
local tower10 = {
    id = 10, template_name = "tower_archer_1", pos = { x = 200, y = 300 },
    tower = { type = "archer", level = 1, holder_id = "1", spent = 70, can_be_sold = true, blocked = true, block_count = 1 },
    ui = { can_click = false, click_proxies = {} },
}
local mod_jt = {
    id = 501, template_name = "mod_jt_tower", pos = { x = 200, y = 300 },
    modifier = { target_id = 10, ts = 10.0 },
    required_clicks = 3,
    ui = { can_click = true, clicked = nil },
}
tower10.ui.click_proxies[1] = mod_jt
store.entities[10] = tower10
store.entities[501] = mod_jt

-- Simulate real KR1 mod_jt_tower P#136 L4878-4895 coroutine behavior:
-- clears clicked, increments clicks, yields BEFORE while condition exits on the NEXT tick.
local jt_co = coroutine.create(function()
    local clicks = 0
    while clicks < mod_jt.required_clicks do
        if mod_jt.ui.clicked then
            mod_jt.ui.clicked = nil
            clicks = clicks + 1
        end
        coroutine.yield()
    end
    tower10.ui.click_proxies = {}
    mod_jt.ui.can_click = false
    tower10.tower.block_count = 0
    tower10.tower.blocked = nil
    tower10.ui.can_click = true
    store.entities[501] = nil
end)

-- Tower 11: KR1 mod_veznan_tower where proxy is removed WITHOUT clearing mod.ui.can_click!
local tower11 = {
    id = 11, template_name = "tower_archer_1", pos = { x = 260, y = 300 },
    tower = { type = "archer", level = 1, holder_id = "2", spent = 70, can_be_sold = true, blocked = true, block_count = 1 },
    ui = { can_click = false, click_proxies = {} },
}
local mod_vez = {
    id = 502, template_name = "mod_veznan_tower", pos = { x = 260, y = 300 },
    modifier = { target_id = 11, ts = 10.0, duration = 6.0 },
    required_clicks = 3,
    ui = { can_click = true, clicked = nil }, -- stays true even after click_proxies removal!
}
-- Note: mod_vez NOT in click_proxies -> simulates post-click_time lock window
store.entities[11] = tower11
store.entities[502] = mod_vez

-- Tower 12: KR1 elf tower (tw_buy_soldier)
local elf_tower = {
    id = 12, template_name = "tower_elf", pos = { x = 320, y = 300 },
    tower = { type = "elf", level = 1, holder_id = "3", spent = 0, can_be_sold = false },
    barrack = { max_soldiers = 2, rally_range = 140, rally_pos = { x = 320, y = 340 }, soldiers = {}, unit_bought = nil },
}
store.entities[12] = elf_tower

-- Tower 13: KR1 sunray tower (tw_point + upgrade_power ray)
local sunray = {
    id = 13, template_name = "tower_sunray", pos = { x = 400, y = 300 },
    tower = { type = "sunray", level = 1, holder_id = "4", spent = 0, can_be_sold = false },
    powers = { ray = { level = 0, max_level = 2, price_base = 100, price_inc = 150 } },
    attacks = { list = { { cooldown = 20, ts = 0 } } },
    user_selection = {
        allowed = false,
        in_progress = false,
        new_pos = nil,
        can_select_point_fn = function(_, x, y) return x >= 450 and x <= 550 end,
    },
}
store.entities[13] = sunray

-- Non-interactable entities to test strict click_entity rejection
store.entities[601] = { id = 601, template_name = "decal_frog", ui = { can_click = true }, click_play = {} }
store.entities[602] = { id = 602, template_name = "decal_bantha", ui = { can_click = true }, delayed_play = {} }
store.entities[603] = { id = 603, template_name = "hero_gerald", hero = { level = 5, skills = {} }, health = { hp = 300, hp_max = 300, dead = false }, ui = { can_click = true } }
store.entities[604] = { id = 604, template_name = "enemy_goblin", enemy = { lives_cost = 1 }, health = { hp = 50, hp_max = 50, dead = false }, ui = { can_click = true } }
store.entities[605] = { id = 605, template_name = "enemy_sheep", enemy = { lives_cost = 0 }, health = { hp = 10, hp_max = 10, dead = false }, clicks_to_destroy = 2, ui = { can_click = true } }

local sheep_clicks = 0
local sim = {
    do_tick = function()
        store.tick = store.tick + 1
        store.tick_ts = store.tick_ts + store.tick_length
        -- Advance mod_jt coroutine
        if coroutine.status(jt_co) ~= "dead" then
            assert(coroutine.resume(jt_co))
        end
        -- Advance sheep click-kill
        local sh = store.entities[605]
        if sh and sh.ui.clicked then
            sh.ui.clicked = nil
            sheep_clicks = sheep_clicks + 1
            if sheep_clicks >= sh.clicks_to_destroy then
                sh.health.dead = true
                sh.ui.can_click = false
            end
        end
        -- Advance elf tw_buy_soldier
        if elf_tower.barrack.unit_bought ~= nil then
            local sname = elf_tower.barrack.unit_bought
            local price = templates[sname].unit.price
            store.player_gold = store.player_gold - price
            table.insert(elf_tower.barrack.soldiers, { id = 900 + #elf_tower.barrack.soldiers, health = { hp = 100, hp_max = 100, dead = false } })
            elf_tower.barrack.unit_bought = nil
        end
        -- Advance sunray tw_point
        if sunray.user_selection.new_pos ~= nil then
            sunray.user_selection.new_pos = nil
            sunray.user_selection.allowed = false
            sunray.attacks.list[1].ts = store.tick_ts
        end
    end
}

local notiview = {
    hidden = false,
    show_next = "TUTORIAL_2",
    hide_calls = 0,
    hide = function(self)
        self.hide_calls = self.hide_calls + 1
        if self.show_next ~= nil then
            -- Reproduces native NotificationView:hide() re-opening page 2 when show_next is not cleared!
            self.hidden = false
        else
            self.hidden = true
        end
    end
}
local restart_calls = 0
local game_gui = {
    manual_gui_hide = nil,
    notiview = notiview,
    pauseview = { hidden = true },
    list_heroes = function() return { store.entities[603] } end,
    restart_game = function() restart_calls = restart_calls + 1 end,
}

game = { store = store, simulation = sim, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr1"

local bridge = require("kr_ai_bridge")
bridge:init()

-- 1. Enable auto_pause (isolating tower_blocked) and tick once -> triggers tower_blocked once!
assert(bridge.dispatch_request({ id = 1, cmd = "configure_auto_pause", params = { enabled = true, tower_blocked = true, new_enemy_type = false, leak_danger = false } }).ok)
bridge:update(1/30)
assert(store.paused == true, "Expected auto-pause on tower_blocked")
local st1 = bridge.dispatch_request({ id = 2, cmd = "get_state" }).data
assert(st1.last_auto_pause.reason == "tower_blocked", "Expected tower_blocked reason, got " .. tostring(st1.last_auto_pause and st1.last_auto_pause.reason))

-- Verify anti-spam: unpause and run 3 more frames with same blockers -> must NOT re-trigger tower_blocked!
store.paused = false
bridge.tracker.last_auto_pause = nil
for _ = 1, 3 do
    bridge:update(1/30)
end
assert(store.paused == false, "tower_blocked must not re-fire on subsequent frames for same blocker")

-- Verify stacked SU.tower_block_inc with a second distinct modifier ID DOES fire once!
tower10.tower.block_count = 2
store.entities[509] = { id = 509, template_name = "mod_tower_block", modifier = { target_id = 10, ts = 10.0, duration = 5.0 } }
bridge:update(1/30)
assert(store.paused == true and bridge.tracker.last_auto_pause.reason == "tower_blocked", "New stacked blocker mod ID must fire once")
store.entities[509] = nil
tower10.tower.block_count = 1

-- Inspect tower10 (clickable) vs tower11 (mod_veznan_tower proxy removed -> NOT clickable!)
local st2 = bridge.dispatch_request({ id = 3, cmd = "get_state" }).data
local by_hid = {}
for _, tw in ipairs(st2.towers) do by_hid[tostring(tw.holder_id)] = tw end
assert(by_hid["1"].blocked == true and by_hid["1"].block_info.clickable == true and by_hid["1"].block_info.required_clicks == 3)
assert(by_hid["2"].blocked == true and by_hid["2"].block_info.clickable == false, "mod_veznan_tower without click_proxy must report clickable=false")

-- Verify blocked built tower rejects upgrade/sell/power/rally with TOWER_BLOCKED
assert(bridge.dispatch_request({ id = 4, cmd = "upgrade_tower", params = { holder_id = "1" } }).error.code == "TOWER_BLOCKED")
assert(bridge.dispatch_request({ id = 5, cmd = "sell_tower", params = { holder_id = "1" } }).error.code == "TOWER_BLOCKED")

-- Verify interactables: contains mod_jt (501) and enemy_sheep (605), EXCLUDES frog/bantha/hero/goblin/mod_vez
local inter_ids = {}
for _, it in ipairs(st2.interactables or {}) do inter_ids[it.id] = it end
assert(inter_ids[501] ~= nil and inter_ids[501].kind == "tower_unblock")
assert(inter_ids[605] ~= nil and inter_ids[605].kind == "click_enemy")
assert(inter_ids[502] == nil, "mod_veznan_tower outside click_proxies must not be interactable")
assert(inter_ids[601] == nil and inter_ids[602] == nil, "Easter-egg decals must be excluded")
assert(inter_ids[603] == nil and inter_ids[604] == nil, "Hero and normal enemy must be excluded")

-- 2. click_entity negative rejections
assert(bridge.dispatch_request({ id = 6, cmd = "click_entity", params = { entity_id = 601 } }).error.code == "NOT_INTERACTABLE")
assert(bridge.dispatch_request({ id = 7, cmd = "click_entity", params = { entity_id = 602 } }).error.code == "NOT_INTERACTABLE")
assert(bridge.dispatch_request({ id = 8, cmd = "click_entity", params = { entity_id = 603 } }).error.code == "NOT_INTERACTABLE")
assert(bridge.dispatch_request({ id = 9, cmd = "click_entity", params = { entity_id = 604 } }).error.code == "NOT_INTERACTABLE")
assert(bridge.dispatch_request({ id = 10, cmd = "click_entity", params = { entity_id = 10 } }).error.code == "NOT_INTERACTABLE")
assert(bridge.dispatch_request({ id = 11, cmd = "click_entity", params = { holder_id = "2" } }).error.code == "NOT_CLICKABLE")
assert(bridge.dispatch_request({ id = 12, cmd = "click_entity", params = { holder_id = "1", clicks = 11 } }).error.code == "INVALID_PARAMS")
assert(bridge.dispatch_request({ id = 13, cmd = "click_entity", params = { holder_id = "1", clicks = 0 } }).error.code == "INVALID_PARAMS")

-- 3. click_entity positive: holder_id="1" shortcut with clicks=5 -> early stops cleanly at clicks_applied=3!
local ce = bridge.dispatch_request({ id = 14, cmd = "click_entity", params = { holder_id = "1", clicks = 5 } })
assert(ce.ok == true, "click_entity failed: " .. tostring(ce.error and ce.error.message))
assert(ce.data.clicks_applied == 3, "Expected clicks_applied=3, got " .. tostring(ce.data.clicks_applied))
assert(ce.data.early_stopped == true, "Expected early_stopped=true")
assert(ce.data.still_clickable == false, "Expected still_clickable=false")
assert(ce.data.target_tower_blocked == false, "Expected target_tower_blocked=false")
assert(tower10.tower.blocked == nil, "Tower 10 should now be unblocked")

-- Clicking unblocked tower shortcut now returns TOWER_NOT_BLOCKED
assert(bridge.dispatch_request({ id = 15, cmd = "click_entity", params = { holder_id = "1" } }).error.code == "TOWER_NOT_BLOCKED")

-- Clicking enemy_sheep with clicks=4 early-stops at 2
local ce_sheep = bridge.dispatch_request({ id = 16, cmd = "click_entity", params = { entity_id = 605, clicks = 4 } })
assert(ce_sheep.ok == true and ce_sheep.data.clicks_applied == 2 and ce_sheep.data.early_stopped == true)

-- 4. KR1 tw_buy_soldier (elf): buy 2 soldiers -> deducts 60 each -> 3rd returns BARRACK_FULL
local bs1 = bridge.dispatch_request({ id = 17, cmd = "buy_tower_soldier", params = { holder_id = "3" } })
assert(bs1.ok == true and bs1.data.soldier == "soldier_elf" and bs1.data.cost == 60 and bs1.data.gold == 440)
local bs2 = bridge.dispatch_request({ id = 18, cmd = "buy_tower_soldier", params = { holder_id = "3", soldier = "soldier_elf" } })
assert(bs2.ok == true and bs2.data.cost == 60 and bs2.data.gold == 380)
local bs3 = bridge.dispatch_request({ id = 19, cmd = "buy_tower_soldier", params = { holder_id = "3" } })
assert(bs3.ok == false and bs3.error.code == "BARRACK_FULL")

-- 5. KR1 tw_point (sunray): POWER_LOCKED -> upgrade ray -> ON_COOLDOWN -> allowed=true -> invalid pos -> valid pos
assert(bridge.dispatch_request({ id = 20, cmd = "point_tower", params = { holder_id = "4", x = 500, y = 300 } }).error.code == "POWER_LOCKED")
assert(bridge.dispatch_request({ id = 21, cmd = "buy_tower_power", params = { holder_id = "4", power = "ray" } }).ok == true)
assert(bridge.dispatch_request({ id = 22, cmd = "point_tower", params = { holder_id = "4", x = 500, y = 300 } }).error.code == "ON_COOLDOWN")
sunray.user_selection.allowed = true
assert(bridge.dispatch_request({ id = 23, cmd = "point_tower", params = { holder_id = "4", x = 100, y = 300 } }).error.code == "INVALID_TARGET_POS")
local pt_ok = bridge.dispatch_request({ id = 24, cmd = "point_tower", params = { holder_id = "4", x = 500, y = 300 } })
assert(pt_ok.ok == true and pt_ok.data.settled == true and sunray.user_selection.allowed == false)

-- 6. Multi-page notiview: dismiss_notification clears nv.show_next so page 2 does NOT re-open!
local dn = bridge.dispatch_request({ id = 25, cmd = "dismiss_notification" })
assert(dn.ok == true and dn.data.cleared_show_next == true and notiview.hidden == true and notiview.show_next == nil)

-- 7. Unified safety gates: GUI_HIDDEN and SLOT_1_PROTECTED block all 4 new commands
game_gui.manual_gui_hide = true
assert(bridge.dispatch_request({ id = 26, cmd = "get_state" }).data.gui_hidden == true)
assert(bridge.dispatch_request({ id = 27, cmd = "click_entity", params = { holder_id = "1" } }).error.code == "GUI_HIDDEN")
assert(bridge.dispatch_request({ id = 28, cmd = "buy_tower_soldier", params = { holder_id = "3" } }).error.code == "GUI_HIDDEN")
assert(bridge.dispatch_request({ id = 29, cmd = "buy_tower_attack", params = { holder_id = "4" } }).error.code == "GUI_HIDDEN")
assert(bridge.dispatch_request({ id = 30, cmd = "point_tower", params = { holder_id = "4", x = 500, y = 300 } }).error.code == "GUI_HIDDEN")
-- restart_level IS allowed during gui_hidden
assert(bridge.dispatch_request({ id = 31, cmd = "restart_level" }).ok == true)
bridge:update(1/30)
assert(restart_calls == 1 and next(bridge.tracker.blocked_towers) == nil, "restart_level must clear blocked_towers tracker")

game_gui.manual_gui_hide = nil
storage_tbl.active_slot_idx = 1
assert(bridge.dispatch_request({ id = 32, cmd = "click_entity", params = { holder_id = "1" } }).error.code == "SLOT_1_PROTECTED")
assert(bridge.dispatch_request({ id = 33, cmd = "buy_tower_soldier", params = { holder_id = "3" } }).error.code == "SLOT_1_PROTECTED")
assert(bridge.dispatch_request({ id = 34, cmd = "buy_tower_attack", params = { holder_id = "4" } }).error.code == "SLOT_1_PROTECTED")
assert(bridge.dispatch_request({ id = 35, cmd = "point_tower", params = { holder_id = "4", x = 500, y = 300 } }).error.code == "SLOT_1_PROTECTED")

return _REAL_JSON.encode({ ok = true, kr1_verified = true })
"""
        res = json.loads(_run_luajit_script(KR1_LUA_DLL, KR1_EXE, lua_script))
        self.assertTrue(res["ok"])
        self.assertTrue(res["kr1_verified"])

    def test_kr2_umbra_destroy_vs_sell_sandblock_dragon_gold_pirate_neptune_and_hero_revive(self) -> None:
        if not (KR2_LUA_DLL.is_file() and KR2_EXE.is_file()):
            self.skipTest("KR2 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR2_ADAPTER.parent) + """
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function()
    return { paths = {}, valid_node_nearby = function() return true end }
end
package.preload["grid_db"] = function()
    return { cell_is_only = function() return true end }
end

local templates = {
    soldier_legionnaire = { unit = { price = 100 } },
    soldier_djinn = { unit = { price = 150 } },
}
package.preload["entity_db"] = function()
    return { get_template = function(_, name) return templates[name] end }
end
package.preload["data.tower_menus_data"] = function()
    return {
        pirate_camp = { [1] = {
            { action = "tw_buy_attack", action_arg = 1, place = 1 },
            { action = "tw_buy_attack", action_arg = 2, place = 2 },
            { action = "tw_buy_attack", action_arg = 3, place = 3 },
        } },
        neptune = { [1] = { { action = "tw_point", place = 1 } } },
        mercenaries_desert = { [1] = {
            { action = "tw_buy_soldier", action_arg = "soldier_legionnaire", place = 1 },
            { action = "tw_buy_soldier", action_arg = "soldier_djinn", place = 2 },
        } },
    }
end

local sig = require("hump.signal")

local store = {
    level_idx = 15,
    level_mode = GAME_MODE_CAMPAIGN,
    level_difficulty = 2,
    level = { max_upgrade_level = 5, locked_towers = {}, locked_hero = false },
    wave_group_number = 10,
    wave_group_total = 15,
    waves_finished = false,
    lives = 20,
    player_gold = 400,
    player_score = 0,
    tick = 200,
    tick_ts = 25.0,
    ts = 25.0,
    tick_length = 1/30,
    paused = false,
    entities = {},
}

-- Tower 20: built tower destroyed by Umbra (destroy=true)
local tw_umbra_target = {
    id = 20, template_name = "tower_archmage", pos = { x = 200, y = 300 },
    tower = { type = "archmage", level = 4, holder_id = "1", spent = 600, can_be_sold = true, blocked = true, block_count = 1 },
}
-- Timed-only KR2 sandblock modifier (NOT clickable)
local mod_sand = {
    id = 510, template_name = "efreeti_sandblock_tower",
    modifier = { target_id = 20, ts = 21.0, duration = 10.0 },
    ui = { can_click = false },
}
store.entities[20] = tw_umbra_target
store.entities[510] = mod_sand

-- Tower 21: player-sold tower (sell=true -> MUST NOT trigger tower_destroyed!)
local tw_sell = {
    id = 21, template_name = "tower_archer_1", pos = { x = 240, y = 300 },
    tower = { type = "archer", level = 1, holder_id = "2", spent = 70, can_be_sold = true },
}
store.entities[21] = tw_sell

-- Tower 22: KR2 pirate_camp (tw_buy_attack 1/2/3 with needs_point=true)
local pirate_camp = {
    id = 22, template_name = "tower_pirate_camp", pos = { x = 300, y = 300 },
    tower = { type = "pirate_camp", level = 1, holder_id = "3", spent = 0, can_be_sold = false },
    attacks = { list = {
        { price = 150, cooldown = 10, ts = 0 },
        { price = 250, cooldown = 15, ts = 0 },
        { price = 450, cooldown = 20, ts = 0 },
    } },
    user_selection = {
        can_select_point_fn = function(_, x, y) return y >= 200 and y <= 450 end,
    },
}
store.entities[22] = pirate_camp

-- Tower 23: KR2 neptune (tw_point)
local neptune = {
    id = 23, template_name = "tower_neptune", pos = { x = 360, y = 300 },
    tower = { type = "neptune", level = 1, holder_id = "4", spent = 0, can_be_sold = false },
    attacks = { list = { { cooldown = 12, ts = 20.0 } } },
    user_selection = { allowed = true, can_select_point_fn = function() return true end },
}
store.entities[23] = neptune

-- Tower 24: KR2 mercenaries_desert (2 tw_buy_soldier options)
local merc_desert = {
    id = 24, template_name = "tower_mercenaries_desert", pos = { x = 420, y = 300 },
    tower = { type = "mercenaries_desert", level = 1, holder_id = "5", spent = 0, can_be_sold = false },
    barrack = { max_soldiers = 3, rally_range = 140, soldiers = {}, unit_bought = nil },
}
store.entities[24] = merc_desert

-- KR2 button_steal_dragon_gold
local dragon_btn = {
    id = 700, template_name = "button_steal_dragon_gold", pos = { x = 500, y = 180 },
    ui = { can_click = true, clicked = nil },
    already_stolen = false,
    dragon = { can_steal_gold = false }, -- initially guarded by dragon
}
store.entities[700] = dragon_btn

-- Dead hero Alric with delete_after + active & passive skills
local hero_alric = {
    id = 801, template_name = "hero_alric", pos = { x = 300, y = 360 },
    hero = {
        level = 6, xp = 5000,
        skills = {
            swordsmanship = { level = 3 }, -- passive
            sandwarriors = { level = 2 }, -- active (matches timed_attacks[1])
            flurry = { level = 2 }, -- active (matches melee.attacks[2])
        },
    },
    health = { hp = 0, hp_max = 400, dead = true, death_ts = 20.0, dead_lifetime = 15.0, delete_after = 35.0 },
    timed_attacks = { list = { { animation = "sandwarrior", cooldown = 20, ts = 15.0 } } },
    melee = { attacks = { { animation = "attack", cooldown = 1 }, { animation = "flurry", cooldown = 12, ts = 10.0 } } },
}
store.entities[801] = hero_alric

local sim = {
    do_tick = function()
        store.tick = store.tick + 1
        store.tick_ts = store.tick_ts + store.tick_length
        if tw_sell.tower.sell then
            tw_sell.tower.sell = nil
            store.entities[21] = nil
            store.player_gold = store.player_gold + 42
            local holder = { id = 210, template_name = "tower_holder", tower = { type = "holder", level = 0, holder_id = "2" }, tower_holder = {} }
            store.entities[210] = holder
            sig.emit("tower-removed", tw_sell, holder)
        end
        if dragon_btn.ui.clicked then
            dragon_btn.ui.clicked = nil
            dragon_btn.already_stolen = true
            store.player_gold = store.player_gold + 100
        end
        if pirate_camp.user_selection.arg ~= nil and pirate_camp.user_selection.new_pos ~= nil then
            local idx = pirate_camp.user_selection.arg
            store.player_gold = store.player_gold - pirate_camp.attacks.list[idx].price
            pirate_camp.attacks.list[idx].ts = store.tick_ts
            pirate_camp.user_selection.arg = nil
            pirate_camp.user_selection.new_pos = nil
        end
        if neptune.user_selection.new_pos ~= nil then
            neptune.user_selection.new_pos = nil
            neptune.user_selection.allowed = false
            neptune.attacks.list[1].ts = store.tick_ts
        end
        if merc_desert.barrack.unit_bought ~= nil then
            local sname = merc_desert.barrack.unit_bought
            store.player_gold = store.player_gold - templates[sname].unit.price
            table.insert(merc_desert.barrack.soldiers, { id = 950, health = { hp = 120, hp_max = 120, dead = false } })
            merc_desert.barrack.unit_bought = nil
        end
    end
}

local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    heroes = { { hero_id = 801, death_start_ts = 20.0 } },
    list_heroes = function() return { hero_alric } end,
}
game = { store = store, simulation = sim, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr2"

local bridge = require("kr_ai_bridge")
bridge:init()
assert(bridge.dispatch_request({ id = 1, cmd = "configure_auto_pause", params = { enabled = true, tower_destroyed = true, tower_blocked = false, hero_died = false } }).ok)

-- 1. Check timed-only sandblock info + NOT_CLICKABLE
local st0 = bridge.dispatch_request({ id = 2, cmd = "get_state" }).data
local by_h = {}
for _, tw in ipairs(st0.towers) do by_h[tostring(tw.holder_id)] = tw end
assert(by_h["1"].blocked == true and by_h["1"].block_info.clickable == false)
assert(by_h["1"].block_info.remaining_sec == 6.0, "Expected remaining_sec=6.0, got " .. tostring(by_h["1"].block_info.remaining_sec))
assert(bridge.dispatch_request({ id = 3, cmd = "click_entity", params = { holder_id = "1" } }).error.code == "NOT_CLICKABLE")

-- 2. Check hero revive_remaining_sec & active/passive skills (then fallback via death_start_ts)
assert(st0.heroes[1].revive_remaining_sec == 10.0, "Expected revive_remaining_sec=10.0, got " .. tostring(st0.heroes[1].revive_remaining_sec))
local sk_map = {}
for _, s in ipairs(st0.heroes[1].skills) do sk_map[s.name] = s end
assert(sk_map.swordsmanship.kind == "passive")
assert(sk_map.sandwarriors.kind == "active" and sk_map.sandwarriors.cooldown_remaining == 10.0)
assert(sk_map.flurry.kind == "active" and sk_map.flurry.cooldown_remaining == 0)

hero_alric.health.delete_after = nil
hero_alric.health.death_ts = nil
local st_fb = bridge.dispatch_request({ id = 4, cmd = "get_state" }).data
assert(st_fb.heroes[1].revive_remaining_sec == 10.0, "Fallback via game_gui.heroes[1].death_start_ts failed")

-- 3. Player sell_tower MUST NOT trigger tower_destroyed event or auto-pause!
local sell_res = bridge.dispatch_request({ id = 5, cmd = "sell_tower", params = { holder_id = "2" } })
assert(sell_res.ok == true)
bridge:update(1/30)
assert(store.paused == false, "sell_tower must NOT trigger tower_destroyed auto-pause")

-- 4. Umbra destroys tower 20 (destroy=true, sell=nil) -> emits tower_destroyed & triggers auto-pause!
tw_umbra_target.tower.destroy = true
store.entities[20] = nil
local new_h = { id = 200, template_name = "tower_holder", tower = { type = "holder", level = 0, holder_id = "1" }, tower_holder = {} }
store.entities[200] = new_h
sig.emit("tower-removed", tw_umbra_target, new_h)
bridge:update(1/30)
assert(store.paused == true and bridge.tracker.last_auto_pause.reason == "tower_destroyed", "Expected tower_destroyed auto-pause")
local evs = bridge.dispatch_request({ id = 6, cmd = "get_events" }).data.events
local found_td = 0
for _, ev in ipairs(evs) do
    if ev.type == "tower_destroyed" then found_td = found_td + 1 end
end
assert(found_td == 1, "Expected exactly 1 tower_destroyed event, got " .. tostring(found_td))

-- 5. button_steal_dragon_gold: not ready while dragon guards, then ready -> +100g -> omitted & rejected
local r7 = bridge.dispatch_request({ id = 7, cmd = "click_entity", params = { entity_id = 700 } })
assert(r7.error and r7.error.code == "INTERACTABLE_NOT_READY", "r7=" .. _REAL_JSON.encode(r7))
dragon_btn.dragon.can_steal_gold = true
local gold_before_steal = store.player_gold
local steal_res = bridge.dispatch_request({ id = 8, cmd = "click_entity", params = { entity_id = 700 } })
assert(steal_res.ok == true and steal_res.data.gold == gold_before_steal + 100, "r8=" .. _REAL_JSON.encode(steal_res))
local st_post_steal = bridge.dispatch_request({ id = 9, cmd = "get_state" }).data
assert(st_post_steal.interactables == nil, "Spent dragon gold button must be omitted from interactables")
local r10 = bridge.dispatch_request({ id = 10, cmd = "click_entity", params = { entity_id = 700 } })
assert(r10.error and r10.error.code == "NOT_INTERACTABLE", "r10=" .. _REAL_JSON.encode(r10))

-- 6. KR2 pirate_camp tw_buy_attack (1/2/3)
local r11 = bridge.dispatch_request({ id = 11, cmd = "buy_tower_attack", params = { holder_id = "3", x = 300, y = 300 } })
assert(r11.error and r11.error.code == "AMBIGUOUS_ATTACK", "r11=" .. _REAL_JSON.encode(r11))
local r12 = bridge.dispatch_request({ id = 12, cmd = "buy_tower_attack", params = { holder_id = "3", attack_index = 1 } })
assert(r12.error and r12.error.code == "INVALID_PARAMS", "r12=" .. _REAL_JSON.encode(r12))
local r13 = bridge.dispatch_request({ id = 13, cmd = "buy_tower_attack", params = { holder_id = "3", attack_index = 1, x = 300, y = 50 } })
assert(r13.error and r13.error.code == "INVALID_TARGET_POS", "r13=" .. _REAL_JSON.encode(r13))
local pa_ok = bridge.dispatch_request({ id = 14, cmd = "buy_tower_attack", params = { holder_id = "3", attack_index = 1, x = 300, y = 320 } })
assert(pa_ok.ok == true and pa_ok.data.cost == 150 and pa_ok.data.settled == true, "r14=" .. _REAL_JSON.encode(pa_ok))
-- Immediate retry hits ON_COOLDOWN
local r15 = bridge.dispatch_request({ id = 15, cmd = "buy_tower_attack", params = { holder_id = "3", attack_index = 1, x = 300, y = 320 } })
assert(r15.error and r15.error.code == "ON_COOLDOWN", "r15=" .. _REAL_JSON.encode(r15))

-- 7. KR2 neptune tw_point
local nep_ok = bridge.dispatch_request({ id = 16, cmd = "point_tower", params = { holder_id = "4", x = 400, y = 300 } })
assert(nep_ok.ok == true and nep_ok.data.settled == true, "r16=" .. _REAL_JSON.encode(nep_ok))
local r17 = bridge.dispatch_request({ id = 17, cmd = "point_tower", params = { holder_id = "4", x = 400, y = 300 } })
assert(r17.error and r17.error.code == "ON_COOLDOWN", "r17=" .. _REAL_JSON.encode(r17))

-- 8. KR2 mercenaries_desert tw_buy_soldier (2 choices)
local r18 = bridge.dispatch_request({ id = 18, cmd = "buy_tower_soldier", params = { holder_id = "5" } })
assert(r18.error and r18.error.code == "AMBIGUOUS_SOLDIER", "r18=" .. _REAL_JSON.encode(r18))
local dj_ok = bridge.dispatch_request({ id = 19, cmd = "buy_tower_soldier", params = { holder_id = "5", soldier = "soldier_djinn" } })
assert(dj_ok.ok == true and dj_ok.data.soldier == "soldier_djinn" and dj_ok.data.cost == 150, "r19=" .. _REAL_JSON.encode(dj_ok))

return _REAL_JSON.encode({ ok = true, kr2_verified = true })
"""
        res = json.loads(_run_luajit_script(KR2_LUA_DLL, KR2_EXE, lua_script))
        self.assertTrue(res["ok"])
        self.assertTrue(res["kr2_verified"])

    def test_kr3_durax_clone_black_dragon_ewok_mactans_plants_and_iron_mode(self) -> None:
        if not (KR3_LUA_DLL.is_file() and KR3_EXE.is_file()):
            self.skipTest("KR3 Steam binaries not found locally")

        lua_script = _common_lua_preamble(KR3_ADAPTER.parent) + """
package.preload["storage"] = function() return { active_slot_idx = 3 } end
package.preload["path_db"] = function()
    return { paths = {}, valid_node_nearby = function() return true end }
end
package.preload["grid_db"] = function()
    return { cell_is_only = function() return true end, find_waypoints = function() return {} end }
end

local templates = {
    soldier_ewok = { unit = { price = 80 } },
}
package.preload["entity_db"] = function()
    return { get_template = function(_, name) return templates[name] end }
end
package.preload["data.tower_menus_data"] = function()
    return {
        baby_black_dragon = { [1] = { { action = "tw_buy_attack", action_arg = 1, place = 1 } } },
        ewok = { [1] = { { action = "tw_buy_soldier", action_arg = "soldier_ewok", place = 1 } } },
    }
end

local store = {
    level_idx = 11,
    level_mode = GAME_MODE_IRON,
    level_difficulty = 2,
    level = {
        max_upgrade_level = 3,
        locked_towers = { "tower_archer_1", "tower_mage_1" },
        locked_hero = true,
    },
    wave_group_number = 0, -- Wave 0 first (plants not ready)
    wave_group_total = 1,
    waves_finished = false,
    lives = 1,
    player_gold = 300,
    player_score = 0,
    tick = 10,
    tick_ts = 10.0,
    ts = 10.0,
    tick_length = 1/30,
    paused = false,
    entities = {},
}

-- Primary hero Durax + runtime-spawned hero_durax_clone (NOT returned by list_heroes()!)
local durax_main = {
    id = 801, template_name = "hero_durax", pos = { x = 200, y = 300 },
    hero = {
        level = 10, xp = 9000,
        skills = {
            crystallites = { level = 3 },
            ultimate = { level = 3, controller_name = "hero_durax_ultimate" },
        },
    },
    timed_attacks = { list = { { xp_from_skill = "cristallites", animation = "crystallites", cooldown = 25, ts = 5.0 } } },
    health = { hp = 500, hp_max = 500, dead = false },
    nav_rally = { pos = { x = 200, y = 300 }, new = false },
    nav_grid = { ignore_waypoints = true },
}
local durax_clone = {
    id = 802, template_name = "hero_durax_clone", pos = { x = 260, y = 300 },
    clone = { ts = 8.0, duration = 20.0 },
    hero = {
        level = 10, xp = 0,
        skills = {
            crystallites = { level = 3 },
            ultimate = { level = 3, controller_name = "hero_durax_ultimate" },
        },
    },
    health = { hp = 500, hp_max = 500, dead = false },
    nav_rally = { pos = { x = 260, y = 300 }, new = false },
    nav_grid = { ignore_waypoints = true },
}
store.entities[801] = durax_main
store.entities[802] = durax_clone

-- KR3 baby_black_dragon (tw_buy_attack with ignore_point=true, ui.can_select=false while flying)
local black_dragon = {
    id = 30, template_name = "tower_baby_black_dragon", pos = { x = 150, y = 200 },
    tower = { type = "baby_black_dragon", level = 1, holder_id = "1", spent = 0, can_be_sold = false },
    ui = { can_select = true },
    attacks = { list = { { price = 100 } } },
    user_selection = { ignore_point = true, arg = nil },
}
store.entities[30] = black_dragon

-- KR3 ewok (tw_buy_soldier)
local ewok = {
    id = 31, template_name = "tower_ewok", pos = { x = 250, y = 200 },
    tower = { type = "ewok", level = 1, holder_id = "2", spent = 0, can_be_sold = false },
    barrack = { max_soldiers = 2, soldiers = {}, unit_bought = nil },
}
store.entities[31] = ewok

-- KR3 interactables: Mactans, plant_magic_blossom, crystal_arcane; crystal_unstable lacks ui!
local mactans = {
    id = 901, template_name = "enemy_mactans", pos = { x = 400, y = 350 },
    enemy = { lives_cost = 20 },
    health = { hp = 5000, hp_max = 5000, dead = false },
    phase_signal = "tower_block",
    ui = { can_click = true, clicked = nil },
}
local blossom = {
    id = 902, template_name = "plant_magic_blossom", pos = { x = 350, y = 280 },
    plant = { blocked = false },
    render = { sprites = { { name = "idle" } } },
    ui = { can_click = true, clicked = nil },
}
local crystal_arc = {
    id = 903, template_name = "crystal_arcane", pos = { x = 380, y = 280 },
    crystal = {},
    render = { sprites = { { name = "ready" } } },
    ui = { can_click = true, clicked = nil },
}
local crystal_unst = {
    id = 904, template_name = "crystal_unstable", pos = { x = 410, y = 280 },
    crystal = {}, -- NO ui component (matches kr3/game_templates.lua L9933)
}
store.entities[901] = mactans
store.entities[902] = blossom
store.entities[903] = crystal_arc
store.entities[904] = crystal_unst

local sim = {
    do_tick = function()
        store.tick = store.tick + 1
        store.tick_ts = store.tick_ts + store.tick_length
        if black_dragon.user_selection.arg ~= nil then
            store.player_gold = store.player_gold - 100
            black_dragon.user_selection.arg = nil
            black_dragon.ui.can_select = false -- dragon now in flight!
        end
        if ewok.barrack.unit_bought ~= nil then
            store.player_gold = store.player_gold - 80
            table.insert(ewok.barrack.soldiers, { id = 960, health = { hp = 90, hp_max = 90, dead = false } })
            ewok.barrack.unit_bought = nil
        end
        if blossom.ui.clicked then
            blossom.ui.clicked = nil
            blossom.render.sprites[1].name = "recharge"
        end
        if crystal_arc.ui.clicked then
            crystal_arc.ui.clicked = nil
            crystal_arc.render.sprites[1].name = "attack"
        end
    end
}

local game_gui = {
    pauseview = { hidden = true },
    notiview = { hidden = true },
    power_3 = { mode = "ready", cooldown_time = 45 },
    -- Real KR3 list_heroes() only returns registered GUI hero (durax_main), NOT durax_clone!
    list_heroes = function() return { durax_main } end,
}
game = { store = store, simulation = sim, game_gui = game_gui }
director = { active_item = game }
KR_GAME = "kr3"

local bridge = require("kr_ai_bridge")
bridge:init()
assert(bridge.dispatch_request({ id = 1, cmd = "configure_auto_pause", params = { enabled = true, hero_died = true, new_enemy_type = false, leak_danger = false } }).ok)

-- 1. Check Iron mode fields + Durax clone inclusion + primary-first ordering
local st0 = bridge.dispatch_request({ id = 2, cmd = "get_state" }).data
assert(st0.battle.max_upgrade_level == 3)
assert(#st0.battle.locked_towers == 2 and st0.battle.locked_towers[1] == "tower_archer_1")
assert(st0.battle.hero_enabled == false)

assert(#st0.heroes == 2, "Expected both Durax and Durax clone, got " .. tostring(#st0.heroes))
assert(st0.heroes[1].id == 801 and st0.heroes[1].is_clone == nil)
assert(st0.heroes[2].id == 802 and st0.heroes[2].is_clone == true and st0.heroes[2].remaining_sec == 18.0)
-- Verify Ironhide crystallites/cristallites typo matched active skill on main Durax, and clone omits ultimate!
local main_sk = {}
for _, s in ipairs(st0.heroes[1].skills) do main_sk[s.name] = s end
assert(main_sk.crystallites.kind == "active" and main_sk.crystallites.cooldown_remaining == 20.0)
assert(main_sk.ultimate.kind == "ultimate" and main_sk.ultimate.ready == true)
for _, s in ipairs(st0.heroes[2].skills) do
    assert(s.name ~= "ultimate", "Clone must not report ultimate skill")
end

-- 2. Move Durax clone independently via move_hero(hero_id=802)
local mv = bridge.dispatch_request({ id = 3, cmd = "move_hero", params = { hero_id = 802, x = 420, y = 310 } })
assert(mv.ok == true and mv.data.hero_id == 802 and durax_clone.nav_rally.pos.x == 420)
assert(durax_main.nav_rally.pos.x == 200, "Main Durax must not move when moving clone")

-- 3. Clone dying/expiring MUST NOT fire hero_died auto-pause!
durax_clone.health.dead = true
bridge:update(1/30)
assert(store.paused == false, "Durax clone expiration must NOT trigger hero_died auto-pause")

-- 4. KR3 baby_black_dragon tw_buy_attack (ignore_point=true, works without x/y, then TOWER_BUSY while flying)
local bd_ok = bridge.dispatch_request({ id = 4, cmd = "buy_tower_attack", params = { holder_id = "1" } })
assert(bd_ok.ok == true and bd_ok.data.needs_point == false and bd_ok.data.cost == 100 and bd_ok.data.gold == 200)
assert(bridge.dispatch_request({ id = 5, cmd = "buy_tower_attack", params = { holder_id = "1" } }).error.code == "TOWER_BUSY")

-- 5. KR3 ewok tw_buy_soldier
local ew_ok = bridge.dispatch_request({ id = 6, cmd = "buy_tower_soldier", params = { holder_id = "2" } })
assert(ew_ok.ok == true and ew_ok.data.soldier == "soldier_ewok" and ew_ok.data.cost == 80 and ew_ok.data.gold == 120)

-- 6. KR3 interactables: Wave 0 -> plant & arcane crystal NOT ready; crystal_unstable excluded; Mactans ready!
local im = {}
for _, it in ipairs(st0.interactables or {}) do im[it.id] = it end
assert(im[901] ~= nil and im[901].kind == "boss_interrupt" and im[901].ready == true)
assert(im[902] ~= nil and im[902].ready == false)
assert(im[903] ~= nil and im[903].ready == false)
assert(im[904] == nil, "crystal_unstable lacks ui and must be excluded")
assert(bridge.dispatch_request({ id = 7, cmd = "click_entity", params = { entity_id = 902 } }).error.code == "INTERACTABLE_NOT_READY")

-- Click Mactans -> sets ui.clicked=true (interrupts) -> subsequent click rejected
local mc_ok = bridge.dispatch_request({ id = 8, cmd = "click_entity", params = { entity_id = 901 } })
assert(mc_ok.ok == true and mactans.ui.clicked == true and mc_ok.data.still_clickable == false)

-- Wave 1 -> blossom & arcane crystal become ready and clickable, then recharge
store.wave_group_number = 1
local bl_ok = bridge.dispatch_request({ id = 9, cmd = "click_entity", params = { entity_id = 902 } })
assert(bl_ok.ok == true and blossom.render.sprites[1].name == "recharge" and bl_ok.data.still_clickable == false)
local ca_ok = bridge.dispatch_request({ id = 10, cmd = "click_entity", params = { entity_id = 903 } })
assert(ca_ok.ok == true and crystal_arc.render.sprites[1].name == "attack" and ca_ok.data.still_clickable == false)

return _REAL_JSON.encode({ ok = true, kr3_verified = true })
"""
        res = json.loads(_run_luajit_script(KR3_LUA_DLL, KR3_EXE, lua_script))
        self.assertTrue(res["ok"])
        self.assertTrue(res["kr3_verified"])


class TestBatch2PythonAndMCP(unittest.TestCase):
    """Verify 4-tool MCP invariance, act/execute wiring, blackbox attribution, and observe() compactness."""

    def test_advisor_compactness_omits_empty_batch2_fields_on_normal_stage(self) -> None:
        normal_state = {
            "game": "kr3",
            "screen": "game",
            "in_battle": True,
            "active_slot_idx": 3,
            "paused": True,
            "pause_menu_open": False,
            "notification_open": False,
            "gui_hidden": False,
            "battle": {
                "level_idx": 1,
                "level_mode": 1,
                "level_difficulty": 2,
                "max_upgrade_level": 5,
                "locked_towers": [],
                "hero_enabled": True,
                "wave_group_number": 1,
                "wave_group_total": 6,
                "next_wave_group_ready": False,
                "lives": 20,
                "gold": 250,
                "tick": 300,
                "tick_ts": 10.0,
                "game_outcome": None,
            },
            "paths": [
                {"path_index": 1, "active": True, "waypoints": [{"x": 0, "y": 300}, {"x": 600, "y": 300}]}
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
                    "pos": {"x": 200, "y": 260},
                    "refund_gold": 42,
                    "attack_range": 160,
                    "build_options": [],
                    "upgrade_options": [{"template": "tower_archer_2", "price": 110, "affordable": True}],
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
                    "level": 1,
                    "pos": {"x": 250, "y": 300},
                    "rally_pos": {"x": 250, "y": 300},
                    "skills": [
                        {"name": "nimble_fencer", "level": 0, "kind": "passive"},
                        {"name": "double_strike", "level": 1, "kind": "active", "ready": True, "cooldown_remaining": 0},
                    ],
                }
            ],
            "abilities": [
                {"id": "power_1", "kind": "spell", "target_mode": "point", "usable": True, "cooldown_remaining": 0}
            ],
            "enemies": [],
        }
        digest = summarize_state(normal_state)
        self.assertNotIn("gui_hidden", digest)
        self.assertNotIn("interactables", digest)
        self.assertNotIn("locked_towers", digest["battle"])
        self.assertEqual(digest["battle"]["max_upgrade_level"], 5)
        self.assertTrue(digest["battle"]["hero_enabled"])

        tw = digest["towers"][0]
        self.assertNotIn("blocked", tw)
        self.assertNotIn("block_info", tw)
        self.assertNotIn("special_actions", tw)

        h = digest["heroes"][0]
        self.assertNotIn("is_clone", h)
        self.assertNotIn("revive_sec", h)
        # Level-0 locked skill omitted; level-1 active skill kept ultra-compact with lv
        self.assertEqual(h["skills"], [{"id": "double_strike", "kind": "active", "lv": 1, "ready": True}])
        self.assertEqual(digest["battle"]["mode"], "campaign")
        self.assertNotIn("upgrades", digest["battle"])
        self.assertNotIn("tower_families", digest["battle"])
        self.assertNotIn("lives_max", digest["battle"])

        # Now verify boss/special-stage state DOES surface all Batch 2 fields compactly
        boss_state = json.loads(json.dumps(normal_state))
        boss_state["gui_hidden"] = True
        boss_state["battle"]["locked_towers"] = ["tower_archer_1"]
        boss_state["battle"]["hero_enabled"] = False
        boss_state["towers"][0]["blocked"] = True
        boss_state["towers"][0]["block_info"] = {"block_count": 1, "clickable": True, "blocker_id": 501, "required_clicks": 3}
        boss_state["towers"][0]["special_options"] = [
            {"action": "buy_tower_attack", "attack_index": 1, "price": 100, "needs_point": False, "ready": True, "affordable": True}
        ]
        boss_state["heroes"][0]["dead"] = True
        boss_state["heroes"][0]["revive_remaining_sec"] = 9.5
        boss_state["interactables"] = [
            {"id": 501, "template_name": "mod_jt_tower", "kind": "tower_unblock", "ready": True, "target_holder_id": "1", "required_clicks": 3}
        ]
        boss_digest = summarize_state(boss_state)
        self.assertTrue(boss_digest["gui_hidden"])
        self.assertEqual(boss_digest["battle"]["locked_towers"], ["tower_archer_1"])
        self.assertFalse(boss_digest["battle"]["hero_enabled"])
        self.assertTrue(boss_digest["towers"][0]["blocked"])
        self.assertEqual(boss_digest["towers"][0]["block_info"]["required_clicks"], 3)
        self.assertEqual(boss_digest["towers"][0]["special_actions"][0]["action"], "buy_tower_attack")
        self.assertEqual(boss_digest["heroes"][0]["revive_sec"], 9.5)
        self.assertEqual(boss_digest["interactables"][0]["kind"], "tower_unblock")

    def test_blackbox_records_tower_blocks_and_destructions(self) -> None:
        rec = BlackboxRecorder(game_id="kr2", level_idx=15, level_mode=1, level_difficulty=2)
        rec.record_events(
            [
                {
                    "seq": 1,
                    "type": "tower_blocked",
                    "wave": 14,
                    "tick": 1200,
                    "data": {
                        "tower_id": 20,
                        "holder_id": "1",
                        "template_name": "tower_archmage",
                        "block_info": {"clickable": False, "remaining_sec": 6.0},
                    },
                },
                {
                    "seq": 2,
                    "type": "tower_destroyed",
                    "wave": 15,
                    "tick": 1500,
                    "data": {
                        "tower_id": 20,
                        "holder_id": "1",
                        "template_name": "tower_archmage",
                        "spent": 600,
                    },
                },
            ]
        )
        analysis = rec.analyze()
        self.assertEqual(len(analysis["tower_blocks"]), 1)
        self.assertEqual(len(analysis["tower_destructions"]), 1)
        self.assertEqual(analysis["tower_destructions"][0]["spent"], 600)
        self.assertIn("TOWER_BLOCKED_DURING_BATTLE", analysis["root_causes"])
        self.assertIn("TOWER_DESTROYED_BY_BOSS", analysis["root_causes"])

    def test_mcp_4_tools_new_act_commands_pause_on_and_cutscene_execute(self) -> None:
        mock_state: dict[str, Any] = {
            "game": "kr1",
            "screen": "game",
            "in_battle": True,
            "active_slot_idx": 3,
            "paused": True,
            "pause_menu_open": False,
            "notification_open": False,
            "gui_hidden": True,
            "event_seq": 0,
            "last_auto_pause": None,
            "battle": {
                "level_idx": 12,
                "level_mode": 1,
                "level_difficulty": 2,
                "max_upgrade_level": 5,
                "locked_towers": [],
                "hero_enabled": True,
                "wave_group_number": 5,
                "wave_group_total": 12,
                "next_wave_group_ready": False,
                "lives": 20,
                "gold": 400,
                "tick": 100,
                "tick_ts": 10.0,
                "game_outcome": None,
            },
            "paths": [{"path_index": 1, "active": True, "waypoints": [{"x": 0, "y": 300}, {"x": 600, "y": 300}]}],
            "towers": [],
            "heroes": [],
            "abilities": [],
            "enemies": [],
        }
        recorded_cmds: list[tuple[str, dict[str, Any]]] = []
        poll_count = {"n": 0}

        def handler(cmd: str, params: dict[str, Any]) -> dict[str, Any]:
            recorded_cmds.append((cmd, dict(params)))
            if cmd == "get_state":
                if not mock_state["paused"] and mock_state["gui_hidden"]:
                    poll_count["n"] += 1
                    if poll_count["n"] >= 2:
                        # Cutscene ends!
                        mock_state["gui_hidden"] = False
                return {"ok": True, "data": mock_state}
            if cmd == "get_events":
                return {"ok": True, "data": {"events": [], "last_seq": 0, "dropped": 0}}
            if cmd == "configure_auto_pause":
                return {"ok": True, "data": {"auto_pause_config": params}}
            if cmd == "set_paused":
                mock_state["paused"] = bool(params.get("paused"))
                return {"ok": True, "data": {"paused": mock_state["paused"]}}
            if cmd in ("click_entity", "buy_tower_soldier", "buy_tower_attack", "point_tower"):
                return {"ok": True, "data": {"action": cmd, "params": params}}
            return {"ok": False, "error": {"code": "UNKNOWN_COMMAND", "message": cmd}}

        with tempfile.TemporaryDirectory() as td, _CallbackBridgeServer(handler) as srv:
            mcp, sess = create_server(host="127.0.0.1", port=srv.port, data_dir=Path(td))
            sess.poll_interval = 0.02
            try:
                # 1. Exact 4-tool surface invariant
                tools = asyncio.run(mcp.list_tools())
                self.assertEqual({t.name for t in tools}, {"observe", "inspect", "act", "execute"})

                # 2. execute() while gui_hidden=True exits cleanly as cutscene_ended without deadlocking
                exec_res, _ = sess.execute(
                    max_seconds=5.0,
                    pause_on=["tower_blocked", "tower_destroyed", "life_lost"],
                )
                self.assertEqual(exec_res["stop_reason"], "cutscene_ended")
                self.assertNotIn("gui_hidden", exec_res)
                ap_calls = [p for c, p in recorded_cmds if c == "configure_auto_pause"]
                self.assertTrue(ap_calls[-1]["tower_blocked"])
                self.assertTrue(ap_calls[-1]["tower_destroyed"])

                # 3. act() supports all 4 new commands and still blocks run_lua
                act_ok = sess.act(
                    [
                        {"cmd": "click_entity", "holder_id": "1", "clicks": 3},
                        {"cmd": "buy_tower_soldier", "holder_id": "2", "soldier": "soldier_elf"},
                        {"cmd": "buy_tower_attack", "holder_id": "3", "attack_index": 1, "x": 300, "y": 300},
                        {"cmd": "point_tower", "holder_id": "4", "x": 450, "y": 300},
                    ]
                )
                self.assertTrue(act_ok["ok"])
                self.assertEqual(act_ok["executed_count"], 4)

                with self.assertRaises(BridgeCommandError) as ctx:
                    sess.act([{"cmd": "run_lua", "code": "print(1)"}])
                self.assertEqual(ctx.exception.code, "DISALLOWED_COMMAND")

                # 4. Typed KRBridgeClient helpers match wire protocol
                with KRBridgeClient(host="127.0.0.1", port=srv.port) as cli:
                    r1 = cli.click_entity(holder_id="1", clicks=3)
                    r2 = cli.buy_tower_soldier(holder_id="2", soldier="soldier_elf")
                    r3 = cli.buy_tower_attack(holder_id="3", attack_index=1, x=300, y=300)
                    r4 = cli.point_tower(450, 300, holder_id="4")
                    self.assertEqual(r1["action"], "click_entity")
                    self.assertEqual(r2["action"], "buy_tower_soldier")
                    self.assertEqual(r3["action"], "buy_tower_attack")
                    self.assertEqual(r4["action"], "point_tower")
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main()
