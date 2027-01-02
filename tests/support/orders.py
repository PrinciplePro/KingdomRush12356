"""In-memory NDJSON with the shipped tower system and optional native blocker."""

import json
import tempfile
from contextlib import contextmanager
from unittest.mock import patch

from mcp_bridge.session import TacticalSession
from tests.support.luajit import SPRITE_FRAMES, native_exchange

BUILD = dict(cmd="build_tower", holder_id="01", template="tower_build_archer")
UPGRADE = dict(cmd="upgrade_tower", holder_id="01", template="tower_archer_2")
UNBLOCK = dict(type="tower_unblock")


def queue(*items, reserve_gold=0):
    return dict(type="purchase_queue", items=list(items), reserve_gold=reserve_gold)


# Real tower_upgrade system, construction and selected power/blocker coroutines.
# Only the clock, ECS insert/remove queues, GUI and scenario stimuli are driven here.
_ENGINE = """
local sys=require("systems").tower_upgrade
local scripts,removed,inserted={},{},{}
simulation.queue_remove_entity=function(self,e) table.insert(removed,e) end
simulation.queue_insert_entity=function(self,e) table.insert(inserted,e) end
local function flush()
    for _,e in ipairs(removed) do store.entities[e.id]=nil; scripts[e]=nil end
    for _,e in ipairs(inserted) do
        store.entities[e.id]=e
        if e.tower and e.tower.type=="build_animation" then scripts[e]=coroutine.create(e.main_script.update) end
    end
    removed,inserted={},{}
end
simulation.do_tick=function()
    tick()
    for e,co in pairs(scripts) do
        local ok,err=coroutine.resume(co,e,store)
        assert(ok,err)
        if coroutine.status(co)=="dead" then scripts[e]=nil end
    end
    sys:on_update(store.tick_length,store.tick_ts,store)
    flush()
end

local function put(name,h)
    local e=spawn(name)
    e.tower.holder_id=h
    return e
end
local a,b,c=put("tower_holder","01"),put("tower_holder","02"),put("tower_archer_1","03")
local storage=require("storage")
local function poll()
    bridge:update(store.tick_length)
    assert(not bridge.last_error,bridge.last_error)
end
local before,after,advance
"""

_WIRE = """
function exchange(line)
    local req=_REAL_JSON.decode(line)
    local cmd,p=req.cmd,req.params or {}
    if cmd=="get_state" and p.poll_epoch and not store.paused then
        for i=1,4000 do
            simulation.do_tick()
            if advance then advance(i) end
            poll()
            if store.paused or store.game_outcome or not gui.notiview.hidden then break end
        end
        assert(store.paused or store.game_outcome or not gui.notiview.hidden,"unbounded advance")
    end
    if before then before(cmd,p) end
    local reply=bridge.process_line(line)
    if after then after(cmd,p) end
    return reply
end
"""


class Wire:
    """In-memory socket. May corrupt one reply after Lua has actually handled the write."""

    def __init__(self, session, exchange):
        self.session = session
        self.exchange = exchange
        self.calls = []
        self.inject = lambda cmd, params, resp: None
        self.buffer = b""

    def sendall(self, wire):
        request = json.loads(wire)
        cmd, params = request["cmd"], request.get("params", {})
        self.calls.append((cmd, params))
        response = json.loads(self.exchange(wire.decode()))
        self.inject(cmd, params, response)
        self.buffer = (json.dumps(response) + "\n").encode()

    def recv(self, n):
        buf, self.buffer = self.buffer[:n], self.buffer[n:]
        return buf

    def close(self):
        self.buffer = b""

    def run(self, *items, reserve=0, both=False, **kw):
        orders = [queue(*items, reserve_gold=reserve)] + ([UNBLOCK] if both else [])
        kw.setdefault("max_seconds", 3)
        return self.session.execute(standing_orders=orders, **kw)[0]

    def sent(self, name):
        return [p for cmd, p in self.calls if cmd == name]

    @property
    def actions(self):
        return self.session._recorder.actions

    @property
    def guards(self):
        return [p["pause_guard"] for p in self.sent("set_paused") if "pause_guard" in p]


@contextmanager
def battle(setup="", gid="kr1"):
    with tempfile.TemporaryDirectory() as tmp, native_exchange(gid, _ENGINE + setup + _WIRE) as exchange:
        session = TacticalSession(data_dir=tmp, poll_interval=0)
        wire = Wire(session, exchange)
        session._client._sock = wire
        with patch.object(session._client, "connect", side_effect=AssertionError("offline only")):
            yield wire


BLOCK_SETUP = SPRITE_FRAMES + """
store.tick_length=1/60
local function block(t)
    local m=spawn("mod_veznan_tower")
    m.pos=t.pos
    m.modifier.target_id,m.modifier.ts=t.id,store.tick_ts
    local co=coroutine.create(m.main_script.update)
    scripts[m]=co
    local ok,err=coroutine.resume(co,m,store)
    assert(ok,err)
end

local orig=simulation.do_tick
simulation.do_tick=function() orig(); for e in pairs(scripts) do if e.modifier then frames(e) end end end
"""

BLOCK = BLOCK_SETUP + """
block(c)
store.player_gold=0
advance=function()
    if c.tower.blocked then store.player_gold=300 end
end
"""
