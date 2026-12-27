"""Offline verification suite for Phase 1B native write commands, guards, 2-tick settlement, and deferred restart."""

from __future__ import annotations

import ctypes
import json
import socket
import sys
import threading
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.smoke_phase1b import run_smoke as run_smoke_1b
from tactics.bridge_client import BridgeCommandError, KRBridgeClient

KRO_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush Origins")
KRO_LUA_DLL = KRO_DIR / "lua51.dll"
KRO_EXE = KRO_DIR / "Kingdom Rush Origins.exe"
LUA_ADAPTER = REPO_ROOT / "adapters" / "kr3" / "kr_ai_bridge.lua"


class TestBridgeClientWriteMethods(unittest.TestCase):
    def test_write_methods_serialize_params_and_propagate_detail(self) -> None:
        received: list[dict] = []

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        port = srv_sock.getsockname()[1]
        srv_sock.listen(2)
        srv_sock.settimeout(2.0)

        def serve() -> None:
            conn, _ = srv_sock.accept()
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line.decode())
                        received.append(req)
                        if req["cmd"] == "upgrade_tower":
                            reply = {
                                "id": req["id"],
                                "ok": False,
                                "error": {
                                    "code": "INSUFFICIENT_GOLD",
                                    "message": "Need 110 gold",
                                    "detail": {"required": 110, "gold": 50},
                                },
                            }
                        else:
                            reply = {"id": req["id"], "ok": True, "data": {"echo_cmd": req["cmd"]}}
                        conn.sendall((json.dumps(reply) + "\n").encode())

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            with KRBridgeClient(port=port, timeout=2.0) as c:
                self.assertEqual(c.build_tower("tower_build_barrack", holder_id="31"), {"echo_cmd": "build_tower"})
                with self.assertRaises(BridgeCommandError) as ctx:
                    c.upgrade_tower(holder_id="31", template="tower_barrack_2")
                self.assertEqual(ctx.exception.code, "INSUFFICIENT_GOLD")
                self.assertEqual(ctx.exception.detail, {"required": 110, "gold": 50})
                self.assertEqual(c.buy_tower_power("burst", tower_id=9), {"echo_cmd": "buy_tower_power"})
                self.assertEqual(c.sell_tower(holder_id="31"), {"echo_cmd": "sell_tower"})
                self.assertEqual(c.set_rally_point(100, 200, holder_id="31"), {"echo_cmd": "set_rally_point"})
                self.assertEqual(c.move_hero(150, 250, hero_id=10), {"echo_cmd": "move_hero"})
                self.assertEqual(c.cast_ability("power_1", x=300, y=400), {"echo_cmd": "cast_ability"})
                self.assertEqual(c.send_next_wave(), {"echo_cmd": "send_next_wave"})
                self.assertEqual(c.dismiss_notification(), {"echo_cmd": "dismiss_notification"})
                self.assertEqual(c.restart_level(), {"echo_cmd": "restart_level"})

            cmds = [r["cmd"] for r in received]
            self.assertEqual(
                cmds,
                [
                    "build_tower",
                    "upgrade_tower",
                    "buy_tower_power",
                    "sell_tower",
                    "set_rally_point",
                    "move_hero",
                    "cast_ability",
                    "send_next_wave",
                    "dismiss_notification",
                    "restart_level",
                ],
            )
            with self.assertRaises(ValueError):
                KRBridgeClient(port=port).sell_tower()
        finally:
            t.join(timeout=2.0)
            srv_sock.close()

    def test_smoke_phase1b_handles_omitted_lua_nil_last_auto_pause(self) -> None:
        """Regression test: Lua nil omits 'last_auto_pause' key from JSON; smoke_phase1b must use .get()."""
        state = {
            "gold": 320,
            "wave": 0,
            "paused": True,
            "built": None,
            "constructing": False,
            "restarted": False,
        }

        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        port = srv_sock.getsockname()[1]
        srv_sock.listen(2)
        srv_sock.settimeout(2.0)

        def tower_obj() -> dict:
            if state["built"] is None:
                return {
                    "id": 1,
                    "holder_id": "31",
                    "is_holder": True,
                    "blocked": False,
                    "constructing": False,
                    "pos": {"x": 200, "y": 250},
                    "build_options": [
                        {"template": "tower_build_barrack", "price": 70, "affordable": True},
                        {"template": "tower_build_archer", "price": 70, "affordable": True},
                    ],
                    "upgrade_options": [],
                }
            return {
                "id": 2,
                "holder_id": "31",
                "is_holder": False,
                "blocked": False,
                "constructing": state["constructing"],
                "can_rally": not state["constructing"],
                "rally_range": 140,
                "rally_pos": {"x": 210, "y": 260},
                "pos": {"x": 200, "y": 250},
                "build_options": [],
                "upgrade_options": [],
            }

        def serve() -> None:
            conn, _ = srv_sock.accept()
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        req = json.loads(line.decode())
                        cmd = req["cmd"]
                        p = req.get("params") or {}
                        reply: dict
                        if cmd == "ping":
                            reply = {"ok": True, "data": {"game": "kr3", "bridge_version": "0.2.0-phase1b", "active_slot_idx": 3}}
                        elif cmd == "configure_auto_pause":
                            reply = {"ok": True, "data": {"auto_pause_config": {"enabled": False}}}
                        elif cmd == "set_paused":
                            state["paused"] = bool(p["paused"])
                            if not state["paused"] and state["constructing"]:
                                state["constructing"] = False
                            reply = {"ok": True, "data": {"paused": state["paused"]}}
                        elif cmd == "get_state":
                            # Intentionally omit 'last_auto_pause' key to match Lua nil -> JSON encoding
                            reply = {
                                "ok": True,
                                "data": {
                                    "screen": "game",
                                    "in_battle": True,
                                    "pause_menu_open": False,
                                    "battle": {
                                        "level_idx": 1,
                                        "wave_group_number": state["wave"],
                                        "gold": state["gold"],
                                        "next_wave_group_ready": state["wave"] == 0,
                                    },
                                    "towers": [tower_obj()],
                                    "heroes": [],
                                    "abilities": [{"id": "power_1", "usable": False, "mode": "locked"}],
                                    "paths": [{"active": True, "waypoints": [{"x": 220, "y": 260}]}],
                                },
                            }
                        elif cmd == "build_tower":
                            state["gold"] -= 70
                            state["built"] = p["template"]
                            state["constructing"] = True
                            reply = {"ok": True, "data": {"settled": True, "cost": 70, "gold": state["gold"], "pulse_ticks": 2, "template": p["template"], "tower": tower_obj()}}
                        elif cmd == "sell_tower":
                            if state["constructing"]:
                                reply = {"ok": False, "error": {"code": "TOWER_UNDER_CONSTRUCTION", "message": "building"}}
                            else:
                                state["gold"] += 70
                                state["built"] = None
                                reply = {"ok": True, "data": {"settled": True, "refund": 70, "gold": state["gold"], "tower": tower_obj()}}
                        elif cmd == "set_rally_point":
                            if p["x"] > 500:
                                reply = {"ok": False, "error": {"code": "OUT_OF_RANGE", "message": "far"}}
                            else:
                                reply = {"ok": True, "data": {"rally_pos": {"x": p["x"], "y": p["y"]}}}
                        elif cmd == "upgrade_tower":
                            reply = {"ok": False, "error": {"code": "TOWER_LOCKED", "message": "locked"}}
                        elif cmd == "send_next_wave":
                            state["wave"] = 1
                            reply = {"ok": True, "data": {"settled": True, "wave_group_number": 1}}
                        elif cmd == "move_hero":
                            reply = {"ok": False, "error": {"code": "HERO_ABSENT", "message": "no hero"}}
                        elif cmd == "cast_ability":
                            reply = {"ok": False, "error": {"code": "ABILITY_LOCKED", "message": "locked"}}
                        elif cmd == "restart_level":
                            state["gold"] = 320
                            state["wave"] = 0
                            state["built"] = None
                            reply = {"ok": True, "data": {"restarting": True, "deferred": True}}
                        else:
                            reply = {"ok": False, "error": {"code": "UNKNOWN", "message": cmd}}
                        reply["id"] = req["id"]
                        conn.sendall((json.dumps(reply) + "\n").encode())

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            res = run_smoke_1b(host="127.0.0.1", port=port, check_slot1_hash=False)
            self.assertEqual(res["status"], "PASS")
            self.assertIsNone(res["steps"]["restart_level"]["last_auto_pause"])
        finally:
            t.join(timeout=2.0)
            srv_sock.close()


@unittest.skipUnless(KRO_LUA_DLL.exists() and KRO_EXE.exists(), "KRO LuaJIT DLL not available")
class TestLuaJIT204Phase1BWrites(unittest.TestCase):
    """Full offline verification of all 9 write actions inside real KR3 lua51.dll (LuaJIT 2.0.4) + game lib/json.lua."""

    def test_all_9_write_commands_and_error_guards_in_real_luajit(self) -> None:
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

-- Mock socket tracking bind count and client liveness across restart
local bind_count = 0
local sent_chunks = {{}}
local recv_queue = {{}}
local accepted = false

local mock_client = {{
    settimeout = function() return 1 end,
    setoption = function() return 1 end,
    receive = function()
        local item = table.remove(recv_queue, 1)
        if not item then return nil, "timeout", "" end
        return item[1], item[2], item[3]
    end,
    send = function(self, s)
        table.insert(sent_chunks, s)
        return #s
    end,
    close = function(self) self._closed = true end,
}}

local mock_server = {{
    setoption = function() return 1 end,
    bind = function() bind_count = bind_count + 1; return 1 end,
    listen = function() return 1 end,
    settimeout = function() return 1 end,
    accept = function()
        if not accepted then accepted = true; return mock_client end
        return nil, "timeout"
    end,
    close = function() end,
}}
package.loaded["socket"] = {{ tcp = function() return mock_server end }}

-- KR3 constants
KR_GAME = "kr3"
version = {{ string = "kr3-desktop-6.4.46" }}
F_FLYING = 1024
NF_RALLY = 1
NF_POWER_1 = 2
GUI_MODE_POWER_1 = 10
TERRAIN_LAND = 1
TERRAIN_ICE = 2
TERRAIN_WATER = 4
TERRAIN_CLIFF = 8
TERRAIN_FAERIE = 16

local emitted_signals = {{}}
package.loaded["hump.signal"] = {{
    emit = function(name, ...) table.insert(emitted_signals, name) end,
}}
package.loaded["klua.vector"] = {{
    v = function(x, y) return {{ x = x, y = y }} end,
}}
package.loaded["utils"] = {{
    is_inside_ellipse = function(p, c, r)
        local dx = p.x - c.x
        local dy = (p.y - c.y) / 0.7
        return (dx*dx + dy*dy) <= (r*r)
    end,
}}

local mock_storage = {{ active_slot_idx = 3 }}
package.loaded["storage"] = mock_storage

package.loaded["data.tower_menus_data"] = {{
    holder = {{
        [1] = {{
            {{ action = "tw_upgrade", action_arg = "tower_build_barrack", place = 1 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_archer", place = 2 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_locked", place = 3 }},
        }},
    }},
    barrack = {{
        [1] = {{
            {{ action = "tw_upgrade", action_arg = "tower_barrack_2", place = 1 }},
            {{ action = "tw_rally", place = 8 }},
            {{ action = "tw_sell", place = 7 }},
        }},
        [2] = {{
            {{ action = "tw_upgrade", action_arg = "tower_barrack_3", place = 1 }},
            {{ action = "tw_rally", place = 8 }},
            {{ action = "tw_sell", place = 7 }},
        }},
        [3] = {{
            {{ action = "tw_upgrade", action_arg = "tower_blade", place = 1 }},
            {{ action = "tw_upgrade", action_arg = "tower_forest", place = 2 }},
            {{ action = "tw_sell", place = 7 }},
        }},
    }},
    archer = {{
        [4] = {{
            {{ action = "upgrade_power", action_arg = "burst", place = 5 }},
            {{ action = "tw_sell", place = 7 }},
        }},
    }},
}}

local templates = {{
    tower_build_barrack = {{ build_name = "tower_barrack_1", tower = {{ type = "build_animation" }} }},
    tower_barrack_1 = {{ tower = {{ type = "barrack", level = 1, price = 70, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_barrack_2 = {{ tower = {{ type = "barrack", level = 2, price = 110, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_barrack_3 = {{ tower = {{ type = "barrack", level = 3, price = 160, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_blade = {{ tower = {{ type = "barrack", level = 4, price = 230, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_forest = {{ tower = {{ type = "barrack", level = 4, price = 250, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_build_archer = {{ build_name = "tower_archer_1", tower = {{ type = "build_animation" }} }},
    tower_archer_1 = {{ tower = {{ type = "archer", level = 1, price = 70, can_be_sold = true, refund_factor = 0.6 }} }},
    tower_build_locked = {{ tower = {{ type = "build_animation", price = 70 }} }},
    hero_elves_archer_ultimate = {{
        can_fire_fn = function(this, x, y, st)
            return x >= 0 and y >= 0 and x <= 1000 and y <= 700
        end,
    }},
}}
package.loaded["entity_db"] = {{
    get_template = function(self, name) return templates[name] end,
}}

-- Road band: 100 <= x <= 600, 200 <= y <= 400; cliff at x < 0
package.loaded["path_db"] = {{
    paths = {{ {{ {{ {{ x = 150, y = 300 }}, {{ x = 500, y = 300 }} }} }} }},
    is_path_active = function() return true end,
    valid_node_nearby = function(self, x, y) return x >= 100 and x <= 600 and y >= 200 and y <= 400 end,
    nodes_to_goal = function() return 50 end,
    nodes_from_start = function() return 50 end,
}}
package.loaded["grid_db"] = {{
    cell_is = function(self, x, y, mask)
        if mask == TERRAIN_CLIFF then return x < 0 end
        if mask == TERRAIN_WATER then return x >= 700 and x <= 800 and y >= 200 and y <= 400 end
        return false
    end,
    cell_is_only = function(self, x, y, mask)
        return x >= 0 and x <= 900 and y >= 0 and y <= 700
    end,
    find_waypoints = function(self, from, fallback, to, valid)
        if to.x == 888 then return nil end -- simulate unreachable island
        return {{ to }}
    end,
}}

-- Realistic 2-tick ECS simulation mock matching lib/klove/simulation.lua + systems.lua tower_upgrade
local next_eid = 100
local function make_sim(store)
    store.pending_inserts = {{}}
    store.pending_removals = {{}}
    return {{
        do_tick = function(self)
            store.tick = store.tick + 1
            store.tick_ts = store.tick * store.tick_length
            -- 1. Flush pending inserts & removals FIRST (exact KR3 simulation.lua order!)
            while #store.pending_inserts > 0 do
                local ne = table.remove(store.pending_inserts, 1)
                store.entities[ne.id] = ne
            end
            while #store.pending_removals > 0 do
                local oe = table.remove(store.pending_removals, 1)
                store.entities[oe.id] = nil
            end
            -- 2. tower_upgrade system
            for _, e in pairs(store.entities) do
                if e.tower and e.tower.sell then
                    local refund = (store.wave_group_number == 0) and e.tower.spent or math.floor(e.tower.spent * 0.6 + 0.5)
                    store.player_gold = store.player_gold + refund
                    next_eid = next_eid + 1
                    local holder = {{
                        id = next_eid,
                        template_name = "tower_holder",
                        pos = {{ x = e.pos.x, y = e.pos.y }},
                        tower_holder = {{ blocked = false }},
                        tower = {{ holder_id = e.tower.holder_id, type = "holder", level = 1, spent = 0, can_be_sold = false }},
                    }}
                    table.insert(store.pending_removals, e)
                    table.insert(store.pending_inserts, holder)
                    e.tower.sell = nil
                elseif e.tower and e.tower.upgrade_to then
                    local tgt = e.tower.upgrade_to
                    local tpl = templates[tgt]
                    local cost = tpl.build_name and templates[tpl.build_name].tower.price or tpl.tower.price
                    store.player_gold = store.player_gold - cost
                    next_eid = next_eid + 1
                    local nt = {{
                        id = next_eid,
                        template_name = tgt,
                        build_name = tpl.build_name,
                        pos = {{ x = e.pos.x, y = e.pos.y }},
                        tower = {{
                            holder_id = e.tower.holder_id,
                            type = tpl.tower.type,
                            level = tpl.tower.level or 1,
                            spent = (e.tower.spent or 0) + cost,
                            can_be_sold = tpl.tower.can_be_sold == true,
                            range_offset = {{ x = 0, y = 0 }},
                        }},
                    }}
                    if tpl.tower.type == "barrack" then
                        nt.barrack = {{
                            rally_pos = {{ x = e.pos.x, y = e.pos.y }},
                            rally_range = 160,
                            rally_terrains = TERRAIN_LAND,
                        }}
                    end
                    table.insert(store.pending_removals, e)
                    table.insert(store.pending_inserts, nt)
                    e.tower.upgrade_to = nil
                end
            end
            -- 3. wave_spawn system
            if store.send_next_wave and store.next_wave_group_ready then
                store.wave_group_number = store.wave_group_number + 1
                store.next_wave_group_ready = nil
                store.send_next_wave = nil
            end
        end,
    }}
end

local hero_ent = {{
    id = 10,
    template_name = "hero_elves_archer",
    pos = {{ x = 300, y = 300 }},
    health = {{ hp = 350, hp_max = 350, dead = false }},
    hero = {{ level = 3, xp = 100, skills = {{ ultimate = {{ level = 1, controller_name = "hero_elves_archer_ultimate" }} }} }},
    nav_rally = {{ pos = {{ x = 300, y = 300 }}, center = {{ x = 300, y = 300 }}, requires_node_nearby = false }},
    nav_grid = {{ valid_terrains = TERRAIN_LAND, valid_terrains_dest = TERRAIN_LAND, ignore_waypoints = false }},
}}

local holder1 = {{
    id = 1,
    template_name = "tower_holder",
    pos = {{ x = 200, y = 260 }},
    tower_holder = {{ blocked = false }},
    tower = {{ holder_id = "31", type = "holder", level = 1, spent = 0, can_be_sold = false }},
}}

local barrack_l1 = {{
    id = 2,
    template_name = "tower_barrack_1",
    pos = {{ x = 300, y = 260 }},
    tower = {{ holder_id = "33", type = "barrack", level = 1, spent = 70, can_be_sold = true, range_offset = {{ x = 0, y = 0 }} }},
    barrack = {{ rally_pos = {{ x = 300, y = 300 }}, rally_range = 160, rally_terrains = TERRAIN_LAND }},
}}

local barrack_l3 = {{
    id = 3,
    template_name = "tower_barrack_3",
    pos = {{ x = 400, y = 260 }},
    tower = {{ holder_id = "35", type = "barrack", level = 3, spent = 340, can_be_sold = true, range_offset = {{ x = 0, y = 0 }} }},
}}

local archer_l4 = {{
    id = 4,
    template_name = "tower_arcane_archer",
    pos = {{ x = 500, y = 260 }},
    tower = {{ holder_id = "37", type = "archer", level = 4, spent = 400, can_be_sold = true }},
    powers = {{ burst = {{ level = 0, max_level = 2, price_base = 200, price_inc = 150, changed = false }} }},
}}

local power_fired = {{}}
local function make_power_btn(slot, mode)
    return {{
        mode = mode,
        cooldown_time = 30,
        start_ts = nil,
        cooldown_view = {{ start_ts = nil }},
        _disabled = false,
        is_disabled = function(self) return self._disabled or self.mode == "locked" or self.mode == "cooldown" end,
        fire = function(self, wx, wy)
            self.mode = "cooldown"
            -- Match real KR3 game_gui.lua P#112 L1895: cooldown start_ts lives on cooldown_view, not btn!
            self.cooldown_view.start_ts = game.store.ts
            table.insert(power_fired, {{ slot = slot, x = wx, y = wy }})
        end,
    }}
end

local restart_calls = 0
local noti_hide_calls = 0
local noti_last_arg = "__unset__"
local bridge = nil

local function build_fresh_store()
    local st = {{
        level_idx = 2,
        level_mode = 1,
        level_difficulty = 2,
        wave_group_number = 0,
        wave_group_total = 6,
        waves_finished = false,
        next_wave_group_ready = {{ group_idx = 1 }}, -- REAL KR3 stores table here!
        lives = 20,
        player_gold = 600,
        player_score = 0,
        tick = 10,
        tick_ts = 10 / 60,
        ts = 100.0,
        tick_length = 1 / 60,
        paused = true,
        game_outcome = nil,
        -- REAL KR3 Stage 2 Campaign puts locked_towers on store.level.locked_towers (store.locked_towers is nil)!
        level = {{
            locked_towers = {{ "tower_archer_3", "tower_barrack_3", "tower_mage_3", "tower_rock_thrower_3", "tower_build_locked" }},
        }},
        locked_towers = nil,
        entities = {{ [1] = holder1, [2] = barrack_l1, [3] = barrack_l3, [4] = archer_l4, [10] = hero_ent }},
    }}
    return st
end

game = {{
    item_name = "game",
    store = build_fresh_store(),
}}
game.simulation = make_sim(game.store)
game.game_gui = {{
    pauseview = {{ hidden = true }},
    notiview = {{
        hidden = true,
        hide = function(self, no_transition)
            noti_hide_calls = noti_hide_calls + 1
            noti_last_arg = no_transition
            -- Match real KR3 NotificationView:hide() (P#232 L4455): sets store.paused = false
            game.store.paused = false
            if not no_transition then
                self.hidden = true
            end
        end,
    }},
    heroes = {{ {{ hero_id = 10 }} }},
    entity_by_id = function(self, id) return game.store.entities[id] end,
    list_heroes = function(self)
        local out = {{}}
        for _, hp in ipairs(self.heroes) do
            local he = game.store.entities[hp.hero_id]
            if he then table.insert(out, he) end
        end
        return out
    end,
    -- Match real KR3 Stage 2 W1 unlock_user_power_handler: sets mode = "unlocked"
    power_1 = make_power_btn(1, "unlocked"),
    power_2 = make_power_btn(2, "unlocked"),
    power_3 = make_power_btn(3, "unlocked"),
    restart_game = function(self)
        restart_calls = restart_calls + 1
        game.store = build_fresh_store()
        game.store.paused = false
        game.store.restart_count = restart_calls
        game.simulation = make_sim(game.store)
        if custom_script and custom_script.game_init then
            custom_script:game_init()
        end
    end,
}}
director = {{ active_item = game }}

bridge = assert(dofile("{adapter_path_lua}"))
assert(bridge:init() == true and bind_count == 1)

-- Verify next_wave_group_ready table fix AND mode="unlocked" abilities in get_state!
local s0 = bridge.dispatch_request({{ id = 1, cmd = "get_state" }})
assert(s0.ok and s0.data.battle.next_wave_group_ready == true, "table next_wave_group_ready must map to true")
assert(s0.data.abilities[1].usable == true and s0.data.abilities[1].mode == "unlocked" and s0.data.abilities[1].target_mode == "point")
assert(s0.data.abilities[2].usable == true and s0.data.abilities[2].mode == "unlocked")
assert(s0.data.abilities[3].usable == true and s0.data.abilities[3].mode == "unlocked" and s0.data.abilities[3].controller_name == "hero_elves_archer_ultimate")

-- 1. Slot 1 hard redline blocks ALL write commands including dismiss_notification and restart_level
mock_storage.active_slot_idx = 1
game.game_gui.notiview.hidden = false
for _, cmd in ipairs({{ "build_tower", "upgrade_tower", "buy_tower_power", "sell_tower", "set_rally_point", "move_hero", "cast_ability", "send_next_wave", "dismiss_notification", "restart_level" }}) do
    local r = bridge.dispatch_request({{ id = 2, cmd = cmd, params = {{ holder_id = "31", template = "tower_build_barrack", power = "burst", x = 200, y = 250, ability_id = "power_1" }} }})
    assert(r.ok == false and r.error.code == "SLOT_1_PROTECTED", "Slot 1 must block " .. cmd)
end
assert(noti_hide_calls == 0, "Slot 1 guard must prevent notiview:hide()")
game.game_gui.notiview.hidden = true
mock_storage.active_slot_idx = 3

-- 2. ESC pause menu open blocks gameplay writes (but allows restart_level)
game.game_gui.pauseview.hidden = false
local r_pm = bridge.dispatch_request({{ id = 3, cmd = "build_tower", params = {{ holder_id = "31", template = "tower_build_barrack" }} }})
assert(r_pm.ok == false and r_pm.error.code == "PAUSE_MENU_OPEN")
game.game_gui.pauseview.hidden = true

-- 3. build_tower: locked rejection, insufficient gold rejection, then valid 2-tick paused settlement!
local r_lk = bridge.dispatch_request({{ id = 4, cmd = "build_tower", params = {{ holder_id = "31", template = "tower_build_locked" }} }})
assert(r_lk.ok == false and r_lk.error.code == "TOWER_LOCKED")

game.store.player_gold = 50
local r_ng = bridge.dispatch_request({{ id = 5, cmd = "build_tower", params = {{ holder_id = "31", template = "tower_barrack_1" }} }})
assert(r_ng.ok == false and r_ng.error.code == "INSUFFICIENT_GOLD")
game.store.player_gold = 600

-- Build using friendly target_template ("tower_barrack_1") while PAUSED + auto-pause enabled (must NOT trip auto-pause!)
bridge.auto_pause.enabled = true
bridge.auto_pause.max_run_seconds = 0.01
local r_bt = bridge.dispatch_request({{ id = 6, cmd = "build_tower", params = {{ holder_id = "31", template = "tower_barrack_1" }} }})
assert(r_bt.ok == true and r_bt.data.settled == true and r_bt.data.pulse_ticks == 2)
assert(r_bt.data.cost == 70 and r_bt.data.gold == 530 and game.store.paused == true)
assert(r_bt.data.tower.constructing == true and r_bt.data.tower.build_name == "tower_barrack_1")
assert(bridge.tracker.last_auto_pause == nil, "2-tick pulse must not misfire auto-pause")
bridge.auto_pause.enabled = false

-- Selling while constructing fails fast
local r_uc = bridge.dispatch_request({{ id = 7, cmd = "sell_tower", params = {{ holder_id = "31" }} }})
assert(r_uc.ok == false and r_uc.error.code == "TOWER_UNDER_CONSTRUCTION")

-- 4. upgrade_tower: ambiguous L3->L4 requires template, linear L1->L2 auto-selects & settles in 2 ticks
local r_amb = bridge.dispatch_request({{ id = 8, cmd = "upgrade_tower", params = {{ holder_id = "35" }} }})
assert(r_amb.ok == false and r_amb.error.code == "AMBIGUOUS_UPGRADE")

local r_up = bridge.dispatch_request({{ id = 9, cmd = "upgrade_tower", params = {{ holder_id = "33" }} }})
assert(r_up.ok == true and r_up.data.settled == true and r_up.data.cost == 110 and r_up.data.gold == 420)
assert(r_up.data.tower.level == 2 and r_up.data.tower.template_name == "tower_barrack_2")
-- Stage 2 lock: L2 tower must NOT expose L3/L4 in upgrade_options and must reject upgrade_tower with UPGRADE_LOCKED!
assert(#r_up.data.tower.upgrade_options == 0, "Stage 2 locked tower_barrack_3 must be filtered out of upgrade_options")
local s_l2 = bridge.dispatch_request({{ id = 901, cmd = "get_state" }})
local found_h33 = nil
for _, tw in ipairs(s_l2.data.towers) do
    if tostring(tw.holder_id) == "33" then found_h33 = tw end
end
assert(found_h33 ~= nil and #found_h33.upgrade_options == 0, "get_state must omit locked L3 upgrade option")
local r_up_auto_lk = bridge.dispatch_request({{ id = 902, cmd = "upgrade_tower", params = {{ holder_id = "33" }} }})
assert(r_up_auto_lk.ok == false and r_up_auto_lk.error.code == "UPGRADE_LOCKED", "auto upgrade to locked L3 must fail with UPGRADE_LOCKED")
local r_up_exp_lk = bridge.dispatch_request({{ id = 903, cmd = "upgrade_tower", params = {{ holder_id = "33", template = "tower_barrack_3" }} }})
assert(r_up_exp_lk.ok == false and r_up_exp_lk.error.code == "UPGRADE_LOCKED", "explicit upgrade to locked L3 must fail with UPGRADE_LOCKED")

-- 5. buy_tower_power: level 0->1 (price_base=200), level 1->2 (price_inc=150), level 2 maxed -> POWER_MAXED, insufficient gold
local r_bp1 = bridge.dispatch_request({{ id = 10, cmd = "buy_tower_power", params = {{ holder_id = "37", power = "burst" }} }})
assert(r_bp1.ok == true and r_bp1.data.cost == 200 and r_bp1.data.new_level == 1 and r_bp1.data.gold == 220)
assert(archer_l4.powers.burst.changed == true and archer_l4.tower.spent == 600)

local r_bp2 = bridge.dispatch_request({{ id = 11, cmd = "buy_tower_power", params = {{ holder_id = "37", power = "burst" }} }})
assert(r_bp2.ok == true and r_bp2.data.cost == 150 and r_bp2.data.new_level == 2 and r_bp2.data.gold == 70)

local r_bp3 = bridge.dispatch_request({{ id = 12, cmd = "buy_tower_power", params = {{ holder_id = "37", power = "burst" }} }})
assert(r_bp3.ok == false and r_bp3.error.code == "POWER_MAXED")

local r_bpx = bridge.dispatch_request({{ id = 13, cmd = "buy_tower_power", params = {{ holder_id = "37", power = "nonexistent" }} }})
assert(r_bpx.ok == false and r_bpx.error.code == "INVALID_POWER")

-- 6. set_rally_point: out of range, off-road terrain, then valid point
local r_ro = bridge.dispatch_request({{ id = 14, cmd = "set_rally_point", params = {{ holder_id = "33", x = 900, y = 900 }} }})
assert(r_ro.ok == false and r_ro.error.code == "OUT_OF_RANGE")

local r_rt = bridge.dispatch_request({{ id = 15, cmd = "set_rally_point", params = {{ holder_id = "33", x = 300, y = 180 }} }})
assert(r_rt.ok == false and r_rt.error.code == "INVALID_TERRAIN")

local r_rok = bridge.dispatch_request({{ id = 16, cmd = "set_rally_point", params = {{ holder_id = "33", x = 320, y = 280 }} }})
assert(r_rok.ok == true and r_rok.data.rally_pos.x == 320 and r_rok.data.rally_pos.y == 280)

-- 7. sell_tower + immediate same-pause rebuild with refund!
local r_sell = bridge.dispatch_request({{ id = 17, cmd = "sell_tower", params = {{ holder_id = "33" }} }})
assert(r_sell.ok == true and r_sell.data.settled == true and r_sell.data.refund == 180 and r_sell.data.gold == 250)
assert(r_sell.data.tower.is_holder == true)

local r_reb = bridge.dispatch_request({{ id = 18, cmd = "build_tower", params = {{ holder_id = "33", template = "tower_build_archer" }} }})
assert(r_reb.ok == true and r_reb.data.settled == true and r_reb.data.gold == 180)

-- 8. move_hero: invalid terrain, unreachable waypoints, dead hero, valid move
local r_hm1 = bridge.dispatch_request({{ id = 19, cmd = "move_hero", params = {{ x = -50, y = 300 }} }})
assert(r_hm1.ok == false and r_hm1.error.code == "INVALID_TERRAIN")

local r_hm2 = bridge.dispatch_request({{ id = 20, cmd = "move_hero", params = {{ x = 888, y = 300 }} }})
assert(r_hm2.ok == false and r_hm2.error.code == "UNREACHABLE_TARGET")

local r_hm3 = bridge.dispatch_request({{ id = 21, cmd = "move_hero", params = {{ x = 250, y = 320 }} }})
assert(r_hm3.ok == true and hero_ent.nav_rally.new == true and hero_ent.nav_rally.pos.x == 250)

-- Verify locked & _disabled ability states before casting
game.game_gui.power_1.mode = "locked"
local s_ab_lk = bridge.dispatch_request({{ id = 211, cmd = "get_state" }})
assert(s_ab_lk.data.abilities[1].usable == false and s_ab_lk.data.abilities[1].unusable_reason == "ABILITY_LOCKED")
local r_p1lk = bridge.dispatch_request({{ id = 212, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 750, y = 300 }} }})
assert(r_p1lk.ok == false and r_p1lk.error.code == "ABILITY_LOCKED")

game.game_gui.power_1.mode = "unlocked"
game.game_gui.power_1._disabled = true
local s_ab_dis = bridge.dispatch_request({{ id = 213, cmd = "get_state" }})
assert(s_ab_dis.data.abilities[1].usable == false and s_ab_dis.data.abilities[1].unusable_reason == "ABILITY_DISABLED")
local r_p1dis = bridge.dispatch_request({{ id = 214, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 750, y = 300 }} }})
assert(r_p1dis.ok == false and r_p1dis.error.code == "ABILITY_DISABLED")
game.game_gui.power_1._disabled = false

-- 9. cast_ability: power_1 cliff rejected + water allowed (from mode="unlocked"), cooldown_view.start_ts tracked accurately,
--    power_2 off-road rejected + road allowed, power_3 hero dead rejected, hero absent rejected!
local r_p1c = bridge.dispatch_request({{ id = 22, cmd = "cast_ability", params = {{ ability_id = "power_1", x = -10, y = 300 }} }})
assert(r_p1c.ok == false and r_p1c.error.code == "INVALID_TERRAIN")

local r_p1w = bridge.dispatch_request({{ id = 23, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 750, y = 300 }} }})
assert(r_p1w.ok == true and r_p1w.data.ability.mode == "cooldown" and r_p1w.data.ability.usable == false)

game.store.ts = game.store.ts + 10.0
local s_p1cd = bridge.dispatch_request({{ id = 231, cmd = "get_state" }})
assert(s_p1cd.data.abilities[1].cooldown_remaining == 20, "cooldown_remaining must read cooldown_view.start_ts")
assert(s_p1cd.data.abilities[1].unusable_reason == "ABILITY_COOLDOWN")

local r_p1cd = bridge.dispatch_request({{ id = 24, cmd = "cast_ability", params = {{ ability_id = "power_1", x = 750, y = 300 }} }})
assert(r_p1cd.ok == false and r_p1cd.error.code == "ABILITY_COOLDOWN")

local r_p2bad = bridge.dispatch_request({{ id = 25, cmd = "cast_ability", params = {{ ability_id = "power_2", x = 750, y = 300 }} }})
assert(r_p2bad.ok == false and r_p2bad.error.code == "INVALID_TERRAIN")

local r_p2ok = bridge.dispatch_request({{ id = 26, cmd = "cast_ability", params = {{ ability_id = "power_2", x = 300, y = 300 }} }})
assert(r_p2ok.ok == true and r_p2ok.data.ability.mode == "cooldown")

-- Hero dead gate for power_3 and move_hero
hero_ent.health.dead = true
local s_dead = bridge.dispatch_request({{ id = 27, cmd = "get_state" }})
assert(s_dead.data.abilities[3].usable == false and s_dead.data.abilities[3].unusable_reason == "HERO_DEAD")
local r_p3d = bridge.dispatch_request({{ id = 28, cmd = "cast_ability", params = {{ ability_id = "power_3", x = 300, y = 300 }} }})
assert(r_p3d.ok == false and r_p3d.error.code == "HERO_DEAD")
local r_hmd = bridge.dispatch_request({{ id = 29, cmd = "move_hero", params = {{ x = 300, y = 300 }} }})
assert(r_hmd.ok == false and r_hmd.error.code == "HERO_DEAD")

-- Hero absent gate for power_3
hero_ent.health.dead = false
game.game_gui.heroes = {{}}
local s_abs = bridge.dispatch_request({{ id = 30, cmd = "get_state" }})
assert(s_abs.data.abilities[3].usable == false and s_abs.data.abilities[3].unusable_reason == "HERO_ABSENT")
local r_p3a = bridge.dispatch_request({{ id = 31, cmd = "cast_ability", params = {{ ability_id = "power_3", x = 300, y = 300 }} }})
assert(r_p3a.ok == false and r_p3a.error.code == "HERO_ABSENT")

-- Restore hero and cast power_3
game.game_gui.heroes = {{ {{ hero_id = 10 }} }}
local r_p3bad = bridge.dispatch_request({{ id = 32, cmd = "cast_ability", params = {{ ability_id = "power_3", x = -50, y = 300 }} }})
assert(r_p3bad.ok == false and r_p3bad.error.code == "INVALID_TERRAIN")
local r_p3ok = bridge.dispatch_request({{ id = 33, cmd = "cast_ability", params = {{ ability_id = "power_3", x = 300, y = 300 }} }})
assert(r_p3ok.ok == true and #power_fired == 3)

-- 10. send_next_wave: ready -> wave 1, second call while not ready -> WAVE_NOT_READY
local r_w1 = bridge.dispatch_request({{ id = 34, cmd = "send_next_wave" }})
assert(r_w1.ok == true and r_w1.data.wave_group_number == 1 and r_w1.data.settled == true)
local r_w2 = bridge.dispatch_request({{ id = 35, cmd = "send_next_wave" }})
assert(r_w2.ok == false and r_w2.error.code == "WAVE_NOT_READY")

-- 10b. dismiss_notification: closed -> NO_NOTIFICATION_OPEN; open -> calls notiview:hide() with NO args & keeps paused
local r_dn_closed = bridge.dispatch_request({{ id = 36, cmd = "dismiss_notification" }})
assert(r_dn_closed.ok == false and r_dn_closed.error.code == "NO_NOTIFICATION_OPEN")

game.game_gui.notiview.hidden = false
game.store.paused = true
local r_dn_open = bridge.dispatch_request({{ id = 37, cmd = "dismiss_notification" }})
assert(r_dn_open.ok == true, "dismiss_notification should succeed when open")
assert(noti_hide_calls == 1 and noti_last_arg == nil, "notiview:hide() must be called with NO arguments")
assert(r_dn_open.data.notification_open == false and r_dn_open.data.paused == true and game.store.paused == true, "keep_paused must restore paused=true")

-- 11. restart_level via TCP socket: reply flushes FIRST, restart runs on NEXT update(),
--     socket stays bound (bind_count == 1), client stays connected, tracker fully reset, allowed even on game_outcome!
game.store.game_outcome = "defeat"
bridge.tracker.seen_enemy_types["enemy_gnoll_reaver"] = true
bridge.tracker.last_auto_pause = {{ reason = "leak_danger" }}

table.insert(recv_queue, {{ nil, "timeout", '{{"id":99,"cmd":"restart_level"}}\\n' }})
bridge:update(0.016) -- Frame N: processes command and flushes ok reply, does NOT restart yet!
assert(restart_calls == 0, "restart_game must be deferred until next frame")
assert(#sent_chunks == 1, "ok reply must flush before reload")
local r_rst = _REAL_JSON.decode(sent_chunks[1])
assert(r_rst.ok == true and r_rst.id == 99 and r_rst.data.restarting == true and r_rst.data.deferred == true)

bridge:update(0.016) -- Frame N+1: executes deferred restart_game()
assert(restart_calls == 1, "deferred restart_game must execute on next frame")
assert(bind_count == 1, "restart must NOT re-bind socket")
assert(#bridge.clients == 1 and not mock_client._closed, "existing TCP client must remain connected across restart")
assert(next(bridge.tracker.seen_enemy_types) == nil and bridge.tracker.last_auto_pause == nil, "tracker must reset on restart")
assert(game.store.wave_group_number == 0 and game.store.player_gold == 600)

-- Follow-up ping on SAME client socket succeeds!
table.insert(recv_queue, {{ nil, "timeout", '{{"id":100,"cmd":"ping"}}\\n' }})
bridge:update(0.016)
assert(#sent_chunks == 2)
local r_post = _REAL_JSON.decode(sent_chunks[2])
assert(r_post.ok == true and r_post.id == 100 and r_post.data.active_slot_idx == 3)

return "PHASE1B_LUAJIT_ALL_PASS"
"""
            code_bytes = harness.encode("utf-8")
            rc = lua.luaL_loadbuffer(L, code_bytes, len(code_bytes), b"@test_phase1b_harness")
            if rc != 0:
                sz = ctypes.c_size_t()
                err = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
                self.fail(f"LuaJIT load error: {err}")
            rc = lua.lua_pcall(L, 0, 1, 0)
            sz = ctypes.c_size_t()
            out = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
            if rc != 0:
                self.fail(f"LuaJIT runtime test failed: {out}")
            self.assertEqual(out, "PHASE1B_LUAJIT_ALL_PASS")
        finally:
            lua.lua_close(L)


if __name__ == "__main__":
    unittest.main(verbosity=2)
