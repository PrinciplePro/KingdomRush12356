"""Offline verification suite for Phase 1A (Python client, LuaJIT 2.0.4 adapter, smoke script, CMD wrapper)."""

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.smoke_phase1a import run_smoke
from tactics.bridge_client import (
    BridgeCommandError,
    BridgeConnectionError,
    BridgeProtocolError,
    KRBridgeClient,
)

KRO_DIR = Path(r"D:\SteamLibrary\steamapps\common\Kingdom Rush Origins")
KRO_LUA_DLL = KRO_DIR / "lua51.dll"
KRO_EXE = KRO_DIR / "Kingdom Rush Origins.exe"
LUA_ADAPTER = REPO_ROOT / "adapters" / "kr3" / "kr_ai_bridge.lua"
LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr3.cmd"


class _ThreadedNDJSONServer:
    """Tiny loopback TCP server for deterministic Python client tests."""

    def __init__(self, handler_fn) -> None:
        self._handler_fn = handler_fn
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                self._handler_fn(conn)


class TestKRBridgeClient(unittest.TestCase):
    def test_fragmented_and_glued_ndjson_framing(self) -> None:
        def handler(conn: socket.socket) -> None:
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            req1 = json.loads(buf.split(b"\n")[0].decode())
            # Drip reply #1 in 3-byte fragments
            wire1 = (json.dumps({"id": req1["id"], "ok": True, "data": {"pong": 1}}) + "\n").encode()
            for i in range(0, len(wire1), 3):
                conn.sendall(wire1[i : i + 3])
                time.sleep(0.002)

            # Read req #2 and send two replies glued together (req2 + req3 pre-buffered on recv test)
            buf = buf.split(b"\n", 1)[1]
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            req2 = json.loads(buf.split(b"\n")[0].decode())
            wire2 = (
                json.dumps({"id": req2["id"], "ok": True, "data": {"step": 2}})
                + "\n"
                + json.dumps({"id": req2["id"] + 1, "ok": True, "data": {"step": 3}})
                + "\n"
            ).encode()
            conn.sendall(wire2)
            # Consume req #3 cleanly
            conn.recv(4096)

        srv = _ThreadedNDJSONServer(handler)
        srv.start()
        try:
            with KRBridgeClient(port=srv.port, timeout=2.0) as client:
                self.assertEqual(client.ping(), {"pong": 1})
                self.assertEqual(client.request("ping"), {"step": 2})
                self.assertEqual(client.request("ping"), {"step": 3})
        finally:
            srv.stop()

    def test_structured_command_error_and_malformed_json(self) -> None:
        def handler(conn: socket.socket) -> None:
            raw = conn.recv(4096)
            req = json.loads(raw.decode().strip())
            if req["cmd"] == "bad_cmd":
                reply = {
                    "id": req["id"],
                    "ok": False,
                    "error": {"code": "NOT_IN_BATTLE", "message": "not active"},
                }
                conn.sendall((json.dumps(reply) + "\n").encode())
            else:
                conn.sendall(b"{broken-json\n")

        srv = _ThreadedNDJSONServer(handler)
        srv.start()
        try:
            with KRBridgeClient(port=srv.port, timeout=2.0) as client:
                with self.assertRaises(BridgeCommandError) as ctx:
                    client.request("bad_cmd")
                self.assertEqual(ctx.exception.code, "NOT_IN_BATTLE")

            with KRBridgeClient(port=srv.port, timeout=2.0) as client:
                with self.assertRaises(BridgeProtocolError):
                    client.request("corrupt")
        finally:
            srv.stop()

    def test_connection_refused_fail_fast(self) -> None:
        # Allocate and close an ephemeral port to ensure nothing is listening
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]
        s.close()
        client = KRBridgeClient(port=unused_port, timeout=0.5)
        with self.assertRaises(BridgeConnectionError):
            client.ping()


class TestSmokePhase1ADryRun(unittest.TestCase):
    def test_smoke_script_bidirectional_pause_and_auto_pause(self) -> None:
        state_lock = threading.Lock()
        sim = {
            "paused": False,
            "tick": 100,
            "tick_ts": 3.33,
            "auto_enabled": False,
            "auto_max_sec": 0.0,
            "run_start_ts": 3.33,
            "last_auto_pause": None,
        }
        stop_sim = threading.Event()

        def sim_loop() -> None:
            while not stop_sim.is_set():
                time.sleep(1.0 / 30.0)
                with state_lock:
                    if not sim["paused"]:
                        sim["tick"] += 1
                        sim["tick_ts"] = round(sim["tick"] / 30.0, 2)
                        if sim["auto_enabled"] and sim["auto_max_sec"] > 0:
                            if sim["tick_ts"] - sim["run_start_ts"] >= sim["auto_max_sec"]:
                                sim["paused"] = True
                                sim["last_auto_pause"] = {
                                    "reason": "max_run_seconds",
                                    "tick": sim["tick"],
                                    "tick_ts": sim["tick_ts"],
                                }

        def handler(conn: socket.socket) -> None:
            buf = b""
            while not stop_sim.is_set():
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    req = json.loads(line.decode())
                    cmd = req["cmd"]
                    params = req.get("params") or {}
                    with state_lock:
                        if cmd == "ping":
                            data = {
                                "game": "kr3",
                                "version": "kr3-desktop-6.4.46",
                                "active_slot_idx": 3,
                                "slot_1_protected": False,
                            }
                        elif cmd == "get_state":
                            data = {
                                "game": "kr3",
                                "screen": "game",
                                "in_battle": True,
                                "active_slot_idx": 3,
                                "slot_1_protected": False,
                                "paused": sim["paused"],
                                "pause_menu_open": False,
                                "last_auto_pause": sim["last_auto_pause"],
                                "battle": {
                                    "level_idx": 1,
                                    "wave_group_number": 1,
                                    "wave_group_total": 7,
                                    "lives": 20,
                                    "gold": 250,
                                    "tick": sim["tick"],
                                    "tick_ts": sim["tick_ts"],
                                },
                                "towers": [{"id": 1, "build_options": [{"template": "tower_build_archer", "price": 70}]}],
                                "heroes": [{"id": 2, "template_name": "hero_elves_archer"}],
                                "abilities": [{"slot": 1, "id": "power_1", "ready": True}],
                                "enemies": [],
                                "paths": [{"path_index": 1, "node_count": 100}],
                            }
                            if params.get("allow_wave_peek"):
                                data["waves_peek"] = {"current_wave": 1, "total_waves": 7, "groups": [{"wave_number": 1}]}
                        elif cmd == "set_paused":
                            sim["paused"] = bool(params["paused"])
                            if not sim["paused"]:
                                sim["run_start_ts"] = sim["tick_ts"]
                            data = {"paused": sim["paused"], "tick": sim["tick"], "tick_ts": sim["tick_ts"]}
                        elif cmd == "configure_auto_pause":
                            if "enabled" in params:
                                sim["auto_enabled"] = bool(params["enabled"])
                            if "max_run_seconds" in params:
                                sim["auto_max_sec"] = float(params["max_run_seconds"])
                            if params.get("clear_last"):
                                sim["last_auto_pause"] = None
                            if not sim["paused"]:
                                sim["run_start_ts"] = sim["tick_ts"]
                            data = {"auto_pause_config": {"enabled": sim["auto_enabled"]}}
                        else:
                            raise AssertionError(f"Unexpected cmd: {cmd}")
                    conn.sendall((json.dumps({"id": req["id"], "ok": True, "data": data}) + "\n").encode())

        sim_thread = threading.Thread(target=sim_loop, daemon=True)
        sim_thread.start()
        srv = _ThreadedNDJSONServer(handler)
        srv.start()
        try:
            res = run_smoke(host="127.0.0.1", port=srv.port, pause_wait=0.15, resume_wait=0.2, auto_pause_sec=0.15)
            self.assertEqual(res["status"], "PASS")
            self.assertTrue(res["verified_paused"])
            self.assertTrue(res["verified_resumed"])
            self.assertTrue(res["verified_auto_pause"])
            self.assertEqual(res["last_auto_pause"]["reason"], "max_run_seconds")
        finally:
            stop_sim.set()
            srv.stop()
            sim_thread.join(timeout=2.0)


@unittest.skipUnless(KRO_LUA_DLL.exists() and KRO_EXE.exists(), "KRO LuaJIT DLL not available")
class TestLuaJIT204AdapterRuntime(unittest.TestCase):
    """Compiles and executes adapters/kr3/kr_ai_bridge.lua inside the real KR3 LuaJIT 2.0.4 VM + game lib/json.lua."""

    def test_real_luajit_syntax_framing_guard_and_autopause(self) -> None:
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
            # Load real game lib/json.lua from KRO exe archive (strictly read-only!)
            with zipfile.ZipFile(KRO_EXE, "r") as zf:
                json_bc = zf.read("lib/json.lua")
            self.assertEqual(lua.luaL_loadbuffer(L, json_bc, len(json_bc), b"@lib/json.lua"), 0)
            self.assertEqual(lua.lua_pcall(L, 0, 1, 0), 0)
            lua.lua_setfield(L, LUA_GLOBALSINDEX, b"_REAL_JSON")

            adapter_path_lua = str(LUA_ADAPTER).replace("\\", "/")
            harness = f"""
package.loaded["json"] = _REAL_JSON

-- Mock non-blocking LuaSocket server/client verifying reuseaddr, 127.0.0.1:18770, partial & glued framing
local mock_recv_queue = {{
    {{ nil, "timeout", '{{"id":1,' }},
    {{ nil, "timeout", '"cmd":"ping"}}\\n{{"id":2,"cmd":"unknown_x"}}\\n{{bad_json\\n' }},
}}
local mock_sent = {{}}
local mock_client_accepted = false
local mock_server_opts = {{}}

local mock_client = {{
    settimeout = function(self, t) self._timeout = t; return 1 end,
    setoption = function(self, k, v) self._opts = self._opts or {{}}; self._opts[k] = v; return 1 end,
    receive = function(self, n)
        local item = table.remove(mock_recv_queue, 1)
        if not item then return nil, "timeout", "" end
        return item[1], item[2], item[3]
    end,
    send = function(self, s)
        table.insert(mock_sent, s)
        return #s
    end,
    close = function(self) self._closed = true end,
}}

local mock_server = {{
    setoption = function(self, k, v) mock_server_opts[k] = v; return 1 end,
    bind = function(self, h, p) mock_server_opts.host = h; mock_server_opts.port = p; return 1 end,
    listen = function(self, n) mock_server_opts.listen = n; return 1 end,
    settimeout = function(self, t) mock_server_opts.timeout = t; return 1 end,
    accept = function(self)
        if not mock_client_accepted then
            mock_client_accepted = true
            return mock_client
        end
        return nil, "timeout"
    end,
    close = function(self) end,
}}

package.loaded["socket"] = {{
    tcp = function() return mock_server end,
}}

-- Mock KR3 globals and runtime modules
KR_GAME = "kr3"
F_FLYING = 1024
version = {{ string = "kr3-desktop-6.4.46" }}

local mock_storage = {{ active_slot_idx = 1 }}
package.loaded["storage"] = mock_storage

package.loaded["data.tower_menus_data"] = {{
    holder = {{
        [1] = {{
            {{ action = "tw_upgrade", action_arg = "tower_build_archer", place = 1 }},
            {{ action = "tw_upgrade", action_arg = "tower_build_locked", place = 2 }},
        }},
    }},
    archer = {{
        [4] = {{
            {{ action = "upgrade_power", action_arg = "burst", place = 5 }},
            {{ action = "tw_sell", place = 8 }},
        }},
    }},
}}

package.loaded["entity_db"] = {{
    get_template = function(self, name)
        local db = {{
            tower_build_archer = {{ build_name = "tower_archer_1", tower = {{ type = "build_animation" }} }},
            tower_archer_1 = {{ tower = {{ price = 70 }} }},
            tower_build_locked = {{ tower = {{ price = 999 }} }},
        }}
        return db[name]
    end,
}}

package.loaded["path_db"] = {{
    paths = {{ {{ {{ {{ x = 10, y = 20 }}, {{ x = 100, y = 200 }} }} }} }},
    is_path_active = function(self, pi) return true end,
    nodes_to_goal = function(self, np) return 100 - (np.ni or 0) end,
    nodes_from_start = function(self, np) return np.ni or 0 end,
}}

package.loaded["wave_db"] = {{
    groups_count = function(self) return 1 end,
    get_group = function(self, i)
        return {{ interval = 30, waves = {{ {{ path_index = 1, spawns = {{ {{ creep = "enemy_gnoll_reaver", max = 5 }} }} }} }} }}
    end,
}}

local hero_ent = {{
    id = 10,
    template_name = "hero_elves_archer",
    pos = {{ x = 300, y = 400 }},
    health = {{ hp = 350, hp_max = 350, dead = false }},
    hero = {{ level = 3, xp = 1200, skills = {{ multishot = {{ level = 2 }} }} }},
    nav_rally = {{ pos = {{ x = 310, y = 410 }} }},
}}

local holder_ent = {{
    id = 1,
    template_name = "tower_holder",
    pos = {{ x = 200, y = 250 }},
    tower_holder = {{ blocked = false }},
    tower = {{ holder_id = "1", type = "holder", level = 1, spent = 0, can_be_sold = false }},
}}

local archer_ent = {{
    id = 2,
    template_name = "tower_arcane_archer",
    pos = {{ x = 400, y = 250 }},
    tower = {{ holder_id = "2", type = "archer", level = 4, spent = 300, can_be_sold = true }},
    powers = {{ burst = {{ level = 1, max_level = 3, price_base = 200, price_inc = 150 }} }},
}}

game = {{
    item_name = "game",
    store = {{
        level_idx = 1,
        level_mode = 1,
        level_difficulty = 2,
        wave_group_number = 0,
        wave_group_total = 7,
        waves_finished = false,
        next_wave_group_ready = true,
        lives = 20,
        player_gold = 220,
        player_score = 0,
        tick = 10,
        tick_ts = 0.33,
        ts = 50.0,
        tick_length = 1/30,
        paused = false,
        game_outcome = nil,
        locked_towers = {{ "tower_build_locked" }},
        entities = {{ [1] = holder_ent, [2] = archer_ent, [10] = hero_ent }},
    }},
    game_gui = {{
        pauseview = {{ hidden = true }},
        list_heroes = function(self) return {{ hero_ent }} end,
        power_1 = {{ mode = "default", cooldown_time = 60, start_ts = 0, is_disabled = function() return false end }},
        power_2 = {{ mode = "cooldown", cooldown_time = 15, start_ts = 45.0, is_disabled = function() return false end }},
        power_3 = {{ mode = "locked", cooldown_time = 40, start_ts = 0, is_disabled = function() return true end }},
    }},
}}
director = {{ active_item = game }}

-- Load adapter
local bridge = assert(dofile("{adapter_path_lua}"))
assert(custom_script == bridge, "global custom_script must be set")

-- 1. Init & framing over mock socket (partial + glued + malformed JSON)
assert(bridge:init() == true)
assert(mock_server_opts.host == "127.0.0.1" and mock_server_opts.port == 18770)
assert(mock_server_opts.reuseaddr == true and mock_server_opts.timeout == 0)

bridge:update(0.016) -- accepts client + reads first partial fragment
assert(#mock_sent == 0, "incomplete line should not emit reply")
bridge:update(0.016) -- reads remainder + glued commands + malformed json
local wire_out = table.concat(mock_sent)
local lines = {{}}
for ln in string.gmatch(wire_out, "([^\\n]+)") do table.insert(lines, ln) end
assert(#lines == 3, "expected 3 replies, got " .. tostring(#lines))
local r1 = _REAL_JSON.decode(lines[1])
local r2 = _REAL_JSON.decode(lines[2])
local r3 = _REAL_JSON.decode(lines[3])
assert(r1.ok == true and r1.id == 1 and r1.data.active_slot_idx == 1 and r1.data.slot_1_protected == true)
assert(r2.ok == false and r2.id == 2 and r2.error.code == "UNKNOWN_COMMAND")
assert(r3.ok == false and r3.error.code == "MALFORMED_JSON")

-- 2. Slot-1 write guard
local ok_w, code_w = bridge.assert_write_allowed()
assert(ok_w == false and code_w == "SLOT_1_PROTECTED")
mock_storage.active_slot_idx = nil
ok_w, code_w = bridge.assert_write_allowed()
assert(ok_w == false and code_w == "NO_ACTIVE_SLOT")
mock_storage.active_slot_idx = 3
ok_w, code_w = bridge.assert_write_allowed()
assert(ok_w == true and code_w == nil)

-- 3. get_state schema (heroes array, abilities array, dynamic build/power options, allow_wave_peek default off)
local st = bridge.dispatch_request({{ id = 10, cmd = "get_state" }})
assert(st.ok == true and st.data.in_battle == true and st.data.waves_peek == nil)
assert(#st.data.heroes == 1 and st.data.heroes[1].template_name == "hero_elves_archer")
assert(#st.data.abilities == 3 and st.data.abilities[1].ready == true and st.data.abilities[2].cooldown_remaining == 10)
assert(#st.data.towers == 2)
assert(#st.data.towers[1].build_options == 1 and st.data.towers[1].build_options[1].price == 70 and st.data.towers[1].build_options[1].affordable == true)
assert(#st.data.towers[2].power_options == 1 and st.data.towers[2].power_options[1].price == 150)

local st_peek = bridge.dispatch_request({{ id = 11, cmd = "get_state", params = {{ allow_wave_peek = true }} }})
assert(st_peek.ok == true and st_peek.data.waves_peek ~= nil and st_peek.data.waves_peek.total_waves == 1)

-- 4. Pause & ESC pauseview guard
local sp = bridge.dispatch_request({{ id = 12, cmd = "set_paused", params = {{ paused = true }} }})
assert(sp.ok == true and game.store.paused == true)
game.game_gui.pauseview.hidden = false
local sp_blocked = bridge.dispatch_request({{ id = 13, cmd = "set_paused", params = {{ paused = false }} }})
assert(sp_blocked.ok == false and sp_blocked.error.code == "PAUSE_MENU_OPEN" and game.store.paused == true)
game.game_gui.pauseview.hidden = true
local sp_ok = bridge.dispatch_request({{ id = 14, cmd = "set_paused", params = {{ paused = false }} }})
assert(sp_ok.ok == true and game.store.paused == false)

-- 5. All 4 Auto-pause events + tracker reset
local cfg = bridge.dispatch_request({{ id = 15, cmd = "configure_auto_pause", params = {{
    enabled = true, wave_start = true, new_enemy_type = true, leak_danger = true, leak_danger_nodes = 12, max_run_seconds = 1.0
}} }})
assert(cfg.ok == true)

-- 5a. wave_start
game.store.wave_group_number = 1
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "wave_start")

-- 5b. new_enemy_type
bridge.dispatch_request({{ id = 16, cmd = "set_paused", params = {{ paused = false }} }})
game.store.entities[100] = {{
    id = 100, enemy = {{}}, template_name = "enemy_gnoll_reaver",
    pos = {{ x = 50, y = 50 }}, health = {{ hp = 80, hp_max = 80, dead = false, armor = 0, magic_armor = 0 }},
    nav_path = {{ pi = 1, spi = 1, ni = 10 }}, motion = {{ max_speed = 30 }}, vis = {{ flags = F_FLYING }},
}}
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "new_enemy_type")

-- Verify flying flag in get_state
local st_en = bridge.dispatch_request({{ id = 17, cmd = "get_state" }})
assert(#st_en.data.enemies == 1 and st_en.data.enemies[1].flying == true and st_en.data.enemies[1].nodes_to_goal == 90)

-- 5c. leak_danger (triggers once per enemy id, no infinite re-pause loop)
bridge.dispatch_request({{ id = 18, cmd = "set_paused", params = {{ paused = false }} }})
game.store.entities[100].nav_path.ni = 92 -- nodes_to_goal = 8 <= 12
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "leak_danger")

bridge.dispatch_request({{ id = 19, cmd = "set_paused", params = {{ paused = false }} }})
bridge:update(0.016)
assert(game.store.paused == false, "same leak_danger enemy must not infinite-loop pause")

-- 5d. max_run_seconds (simulation clock tick_ts)
game.store.tick_ts = game.store.tick_ts + 1.05
bridge:update(0.016)
assert(game.store.paused == true and bridge.tracker.last_auto_pause.reason == "max_run_seconds")

-- 5e. Reset tracker on game_init() and leaving battle
bridge:game_init()
assert(bridge.tracker.last_auto_pause == nil and next(bridge.tracker.seen_enemy_types) == nil)
director.active_item = {{ item_name = "map" }}
local st_map = bridge.dispatch_request({{ id = 20, cmd = "get_state" }})
assert(st_map.ok == true and st_map.data.screen == "map" and st_map.data.in_battle == false)
local sp_out = bridge.dispatch_request({{ id = 21, cmd = "set_paused", params = {{ paused = true }} }})
assert(sp_out.ok == false and sp_out.error.code == "NOT_IN_BATTLE")

return "LUAJIT_ALL_PASS"
"""
            code_bytes = harness.encode("utf-8")
            rc = lua.luaL_loadbuffer(L, code_bytes, len(code_bytes), b"@test_harness")
            if rc != 0:
                sz = ctypes.c_size_t()
                err = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
                self.fail(f"LuaJIT load error: {err}")
            rc = lua.lua_pcall(L, 0, 1, 0)
            sz = ctypes.c_size_t()
            out = lua.lua_tolstring(L, -1, ctypes.byref(sz)).decode("utf-8", "replace")
            if rc != 0:
                self.fail(f"LuaJIT runtime test failed: {out}")
            self.assertEqual(out, "LUAJIT_ALL_PASS")
        finally:
            lua.lua_close(L)


class TestLaunchWrapperCmd(unittest.TestCase):
    def test_launch_kr3_cmd_sets_lua_path_and_forwards_args(self) -> None:
        probe = "import json, os, sys; print(json.dumps({'lua_path': os.environ.get('LUA_PATH'), 'argv': sys.argv[1:]}))"
        res = subprocess.run(
            [str(LAUNCH_CMD), sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(res.stdout.strip())
        expected_lua_path = (
            str(REPO_ROOT / "adapters" / "kr3")
            + r"\?.lua;"
            + str(REPO_ROOT / "adapters" / "love2d_common")
            + r"\?.lua;;"
        )
        self.assertEqual(parsed["lua_path"], expected_lua_path)
        self.assertEqual(parsed["argv"], ["-custom_script", "kr_ai_bridge", "-windowed"])

    def test_launch_kr3_cmd_no_args_fails_fast(self) -> None:
        res = subprocess.run(
            [str(LAUNCH_CMD)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
