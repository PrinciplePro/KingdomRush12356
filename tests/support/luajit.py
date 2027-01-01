"""Runs Lua inside each game's own lua51.dll with its embedded modules. Archives are opened read-only."""

from __future__ import annotations

import ctypes
import json
import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tests.support.paths import (
    COMMON_DIR,
    KR1_ADAPTER,
    KR1_EXE,
    KR1_LUA_DLL,
    KR2_ADAPTER,
    KR2_EXE,
    KR2_LUA_DLL,
    KR3_ADAPTER,
    KR3_EXE,
    KR3_LUA_DLL,
)

GAMES = ("kr1", "kr2", "kr3")


def run_luajit(dll_path: Path, exe_path: Path, source: str, preloads: Iterable[tuple[str, str]] = ()) -> str:
    """Return the script's string result. `_REAL_JSON` is the game's own lib/json.lua."""
    with _vm(dll_path, exe_path, preloads) as run:
        return run(source)


@contextmanager
def _vm(dll_path: Path, exe_path: Path, preloads: Iterable[tuple[str, str]]) -> Iterator[Callable[..., str]]:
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
    lua.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lua.lua_pushlstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    lua.lua_close.argtypes = [ctypes.c_void_p]
    globals_index = -10002

    L = lua.luaL_newstate()
    if not L:
        raise AssertionError("luaL_newstate() returned NULL")

    def top() -> bytes:
        return lua.lua_tolstring(L, -1, ctypes.byref(ctypes.c_size_t())) or b""

    def check(status: int, what: str) -> None:
        if status != 0:
            raise AssertionError(f"{what}: {top().decode('utf-8', errors='replace')}")

    def load(code: bytes, chunk: str) -> None:
        check(lua.luaL_loadbuffer(L, code, len(code), chunk.encode()), f"Lua compile error in {chunk}")

    try:
        lua.luaL_openlibs(L)
        with zipfile.ZipFile(exe_path, "r") as archive:
            load(archive.read("lib/json.lua"), "@lib/json.lua")
            check(lua.lua_pcall(L, 0, 1, 0), "Lua init error in lib/json.lua")
            lua.lua_setfield(L, globals_index, b"_REAL_JSON")
            for name, member in preloads:
                load(archive.read(member), f"@{member}")
                lua.lua_setfield(L, globals_index, b"_PRELOAD_FN")
                load(f"package.preload[{name!r}] = _PRELOAD_FN; _PRELOAD_FN = nil".encode(), "=preload_reg")
                check(lua.lua_pcall(L, 0, 0, 0), f"Lua preload error in {member}")
        def run(source: str, line: str | None = None) -> str:
            load(source.encode("utf-8"), "=kr_test")
            if line is not None:
                wire = line.encode("utf-8")
                lua.lua_pushlstring(L, wire, len(wire))
            check(lua.lua_pcall(L, int(line is not None), 1, 0), "Lua runtime error")
            result = top().decode("utf-8")
            lua.lua_settop(L, 0)
            return result

        yield run
    finally:
        lua.lua_close(L)


def common_lua_preamble(adapter_dir: Path) -> str:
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


def build_full_game_preloads(gid: str, exe_path: Path) -> list[tuple[str, str]]:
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


def love_stub_preamble(adapter_dir: Path, gid: str) -> str:
    return (
        common_lua_preamble(adapter_dir)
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


def _fixture(gid: str) -> tuple[Path, Path, str]:
    adapter, dll, exe = {
        "kr1": (KR1_ADAPTER, KR1_LUA_DLL, KR1_EXE),
        "kr2": (KR2_ADAPTER, KR2_LUA_DLL, KR2_EXE),
        "kr3": (KR3_ADAPTER, KR3_LUA_DLL, KR3_EXE),
    }[gid]
    preamble = love_stub_preamble(adapter.parent, gid) + """
package.loaded.storage = { active_slot_idx = 3 }
local i18n = require("i18n")
i18n.current_locale = "en"
i18n.msgs = { en = require("strings_en") }
local E = require("entity_db")
E.components = {}; E.entities = {}; E.last_id = 1
require("components"); require("templates"); require("game_templates")
local P = require("path_db")
P.paths = {}
require("sound_db").queue = function() end
simulation = { queue_insert_entity = function() end }
"""
    return dll, exe, preamble


def run_native(gid: str, script: str) -> Any:
    """Real desktop VM, entity templates, menus and scripts. No game boot or storage access."""
    dll, exe, preamble = _fixture(gid)
    return json.loads(run_luajit(dll, exe, preamble + script, build_full_game_preloads(gid, exe)))


@contextmanager
def native_exchange(gid: str, setup: str) -> Iterator[Callable[[str], str]]:
    """One offline battle across real NDJSON requests. Pass each line as data to the fixture's exchange function."""
    dll, exe, preamble = _fixture(gid)
    with _vm(dll, exe, build_full_game_preloads(gid, exe)) as run:
        # Load the shipped dispatcher before the shared test preamble installs
        # its stub. Purchase receipts depend on the native reward signals.
        run('require("hump.signal")\n' + preamble + BATTLE + PATHS + setup)
        yield lambda line: run("return exchange(...)", line)


BATTLE = """
local store = {
    level_idx = 1, level_mode = GAME_MODE_CAMPAIGN, level_difficulty = 3, level = {},
    wave_group_number = 0, wave_group_total = 15, lives = 20, player_gold = 300,
    tick = 300, tick_ts = 10, ts = 10, tick_length = 1/30, paused = true, entities = {},
}
local gui = { pauseview = { hidden = true }, notiview = { hidden = true }, list_heroes = function() return {} end }
local function tick()
    store.tick = store.tick + 1
    store.tick_ts = store.tick_ts + store.tick_length
end
simulation.do_tick = tick
game = { store = store, game_gui = gui, simulation = simulation }
director = { active_item = game }
local bridge = require("kr_ai_bridge")
bridge:init()
local function send(cmd, params)
    return bridge.dispatch_request({ cmd = cmd, params = params })
end
local function call(cmd, params)
    local r = send(cmd, params)
    assert(r.ok, r.error and r.error.message)
    return r.data
end
local function spawn(name)
    local e = E:create_entity(name)
    store.entities[e.id] = e
    return e
end
"""

PATHS = """
KR_PATH_GAME = KR_GAME
local function load_entry(name)
    local key = name:gsub("^"..KR_GAME.."/",""):gsub("%.lua$",""):gsub("/",".")
    return (assert(package.preload[key], name))
end
love.filesystem.load = load_entry
love.filesystem.isFile = function(name) return load_entry(name) ~= nil end
local G = require("grid_db")
local function level_paths(idx)
    local name = string.format("level%02d",idx)
    assert(G:load(name))
    P:load(name,{left=0, right=REF_W, top=REF_H, bottom=0})
    assert(#P.paths>0)
    store.level_idx = idx
end
"""

ENEMY_ON_PATH = """
local function enemy(name,ni)
    local e=spawn(name)
    e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=1,1,ni
    e.pos=P.paths[1][1][ni]
    if type(e.health.hp_max)=="table" then e.health.hp_max=e.health.hp_max[store.level_difficulty] end
    e.health.hp=e.health.hp_max
    return e
end
"""

# Drive native animation waits without a window or a renderer.
SPRITE_FRAMES = """
local A=require("klove.animation_db")
A.tick_length=store.tick_length
A:load()
local function frames(e,group)
    for _,s in ipairs(e.render.sprites) do
        if s.prefix and s.name and (not group or s.group==group) then
            local _,runs,f=A:fn(s.prefix.."_"..s.name,store.tick_ts-s.ts+(s.time_offset or 0),s.loop,s.fps)
            s.runs,s.frame_idx=runs,f
        end
    end
end
"""

L02_ROSTER = """
level_paths(2)
local level = require("data.levels.level02_" .. (KR_GAME=="kr2" and "loc" or "data"))
for _,v in ipairs(level.entities_list or level.holders) do
    if level.holders or (v.template:find("^tower_") and
            (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN)) then
        local name = v.template or (v.type=="legionarcher" and "tower_archer_hammerhold" or "tower_holder")
        local e = spawn(name)
        e.pos = v.pos
        e.tower.holder_id = v["tower.holder_id"] or v.id
        e.tower.default_rally_pos = v["tower.default_rally_pos"] or v.rally_pos
        if e.barrack then e.barrack.rally_pos = e.tower.default_rally_pos end
    end
end
"""


def native(gid: str, script: str) -> Any:
    return run_native(gid, BATTLE + PATHS + script)
