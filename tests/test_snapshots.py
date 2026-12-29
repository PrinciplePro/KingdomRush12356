"""Reviewed outputs of the MCP surface and of the real Lua bridge in all three games.

They pin current behaviour for later refactors. A change here is a contract change to review, not a file to
refresh. See tests/support/snapshots.py. The game data comes from the installed 6.4.46 builds.
"""

import asyncio
import unittest

from mcp_bridge.server import create_server
from mcp_bridge.session import ALLOWED_ACT_COMMANDS, TacticalSession
from tests.support.luajit import GAMES, L02_ROSTER, native
from tests.support.snapshots import assert_snapshot, without_game_prose

# Settles orders the way the engine does, one simulation tick at a time and in entity order.
_ENGINE = """
local function replace(e, name)
    local t = spawn(name)
    t.pos, t.tower.holder_id, t.tower.default_rally_pos = e.pos, e.tower.holder_id, e.tower.default_rally_pos
    if t.barrack then t.barrack.rally_pos = t.tower.default_rally_pos end
    t.tower.spent = e.tower.spent
    store.entities[e.id] = nil
    return t
end
simulation.do_tick = function()
    tick()
    local ids = {}
    for id in pairs(store.entities) do ids[#ids+1] = id end
    table.sort(ids)
    for _,id in ipairs(ids) do
        local e = store.entities[id]
        local t = e.tower
        if t and t.upgrade_to then
            local new = replace(e, t.upgrade_to)
            local price = E:get_template(new.build_name or t.upgrade_to).tower.price
            store.player_gold = store.player_gold - price
            new.tower.spent = (t.spent or 0) + price
        elseif t and t.sell then
            store.player_gold = store.player_gold + math.floor(t.spent * 0.6)
            replace(e, "tower_holder").tower.spent = 0
        end
    end
    if store.send_next_wave then
        store.send_next_wave, store.next_wave_group_ready = nil, nil
        store.wave_group_number = store.wave_group_number + 1
    end
end
local function at(holder_id)
    for _,e in pairs(store.entities) do
        if e.tower and tostring(e.tower.holder_id) == tostring(holder_id) then return e end
    end
end
local log = {}
local function step(cmd, params, label)
    log[#log+1] = {cmd=cmd, params=params, label=label, reply=send(cmd, params)}
    return log[#log].reply
end
"""

_BATTLEFIELD = _ENGINE + L02_ROSTER + """
store.player_gold = 5000
local holders = {}
for _,e in pairs(store.entities) do
    if e.tower and e.tower_holder and not e.tower_holder.blocked then holders[#holders+1] = e end
end
table.sort(holders, function(a,b) return a.id < b.id end)
local h1, h2 = holders[1].tower.holder_id, holders[2].tower.holder_id
local road = P.paths[1][1]
for i=1,2 do
    local btn = {mode="ready", cooldown_time=60}
    btn.fire = function() btn.mode, btn.cooldown_view = "cooldown", {start_ts=store.ts} end
    gui["power_"..i] = btn
end
local out = {idle=call("get_state")}
"""

_WRITES = """
step("set_paused", {paused=true})
step("build_tower", {holder_id=h1, template="tower_build_barrack"})
step("sell_tower", {holder_id=h1}, "under construction")
replace(at(h1), at(h1).build_name)
local rally = at(h1).barrack.rally_pos
step("set_rally_point", {holder_id=h1, x=rally.x, y=rally.y})
step("upgrade_tower", {holder_id=h1})
step("build_tower", {holder_id=h2, template="tower_build_archer"})
replace(at(h2), at(h2).build_name)

local hero = spawn(({kr1="hero_gerald", kr2="hero_alric", kr3="hero_elves_archer"})[KR_GAME])
hero.hero.level, hero.hero.xp = 1, 0
if hero.hero.fn_level_up then hero.hero.fn_level_up(hero, store) end
hero.health.hp = hero.health.hp_max
hero.pos = road[60]
hero.nav_rally.pos = hero.pos
gui.heroes = {{hero_id=hero.id}}
gui.list_heroes = function() return {hero} end
step("move_hero", {hero_id=hero.id, x=road[70].x, y=road[70].y})
step("move_hero", {near_tower="T"..h1})
step("move_hero", {near_tower="T"..h1, offset="front"})
step("cast_ability", {ability_id="power_1", x=road[50].x, y=road[50].y})
step("cast_ability", {slot=2, x=road[50].x, y=road[50].y})
step("cast_ability", {ability_id="power_1", x=road[50].x, y=road[50].y}, "cooling down")

store.next_wave_group_ready = {group_idx=1, interval=0, waves={}}
step("send_next_wave")
step("send_next_wave", nil, "not ready")
local names = ({
    kr1={"enemy_goblin","enemy_shaman","enemy_gargoyle"},
    kr2={"enemy_desert_wolf_small","enemy_umbra_piece","enemy_wasp_queen"},
    kr3={"enemy_twilight_elf_harasser","enemy_twilight_scourger_banshee","enemy_boomshrooms"},
})[KR_GAME]
for i,name in ipairs(names) do
    local e = spawn(name)
    e.nav_path.pi, e.nav_path.spi, e.nav_path.ni = 1, 1, 20*i
    e.pos = road[20*i]
    if type(e.health.hp_max) == "table" then e.health.hp_max = e.health.hp_max[store.level_difficulty] end
    e.health.hp = e.health.hp_max
end
tick()
out.busy = call("get_state")
out.card = call("get_state", {tower_details=true, holder_id=h1}).towers

step("sell_tower", {holder_id=h2})
local special = ({
    kr1={powers="tower_ranger", units="tower_elf", aim="tower_sunray"},
    kr2={powers="tower_crossbow", units="tower_barrack_mercenaries", attack="tower_pirate_camp", aim="tower_neptune"},
    kr3={powers="tower_arcane", units="tower_ewok", attack="tower_black_baby_dragon"},
})[KR_GAME]
local id = 90
for _,kind in ipairs({"powers","units","attack","aim"}) do
    if special[kind] then
        id = id + 1
        local t = spawn(special[kind])
        t.tower.holder_id, t.pos = id, road[80]
        if t.barrack then t.barrack.rally_pos = road[80] end
        special[kind] = id
    end
end
local power, soldier
for _,t in ipairs(call("get_state").towers) do
    if t.holder_id == special.powers then power = t.power_options[1].power end
    if t.holder_id == special.units then soldier = t.special_options[1].soldier end
end
step("buy_tower_power", {holder_id=special.powers, power=power})
step("buy_tower_soldier", {holder_id=special.units, soldier=soldier})
if special.attack then step("buy_tower_attack", {holder_id=special.attack, attack_index=1, x=road[60].x, y=road[60].y}) end
if special.aim then
    step("point_tower", {holder_id=special.aim, x=road[60].x, y=road[60].y}, "not charged")
    local t = at(special.aim)
    if t.powers and t.powers.ray then t.powers.ray.level = 1 end
    t.attacks.list[1].ts = store.tick_ts - t.attacks.list[1].cooldown - store.tick_length
    t.user_selection.allowed = true
    step("point_tower", {holder_id=special.aim, x=road[40].x, y=road[40].y}, "on an enemy")
end
gui.notiview.hidden = false
gui.notiview.hide = function(view) view.hidden = true end
step("dismiss_notification")
gui.restart_game = function() end
step("restart_level")
bridge.pending_restart = false
out.writes = log
return _REAL_JSON.encode(out)
"""

_ERRORS = """
local hero = spawn(({kr1="hero_gerald", kr2="hero_alric", kr3="hero_elves_archer"})[KR_GAME])
gui.heroes = {{hero_id=hero.id}}
store.player_gold = 5000
call("build_tower", {holder_id=h1, template="tower_build_barrack"})
replace(at(h1), at(h1).build_name)
call("build_tower", {holder_id=h2, template="tower_build_archer"})
replace(at(h2), at(h2).build_name)
local h3 = holders[3].tower.holder_id
local tests = {
    {"set_paused", {}}, {"set_paused", {paused="yes"}},
    {"configure_auto_pause", {wave_start=1}}, {"configure_auto_pause", {leak_danger_nodes=-1}},
    {"configure_auto_pause", {leak_critical_nodes="x"}}, {"configure_auto_pause", {leak_critical_eta=-1}},
    {"configure_auto_pause", {max_run_seconds=-1}}, {"configure_auto_pause", {gold_threshold=-1}},
    {"configure_auto_pause", {hero_low_hp=1}},
    {"build_tower", {}}, {"build_tower", {template="tower_build_archer", holder_id="none"}},
    {"build_tower", {template="nope", holder_id=h3}}, {"build_tower", {template="tower_build_archer", holder_id=h1}},
    {"upgrade_tower", {holder_id="none"}}, {"upgrade_tower", {holder_id=h1, template="nope"}},
    {"upgrade_tower", {holder_id=h3}},
    {"buy_tower_power", {holder_id=h1}}, {"buy_tower_power", {holder_id="none", power="x"}},
    {"buy_tower_power", {holder_id=h1, power="x"}},
    {"sell_tower", {holder_id="none"}}, {"sell_tower", {holder_id=h3}},
    {"set_rally_point", {holder_id=h1}}, {"set_rally_point", {holder_id="none", x=1, y=1}},
    {"set_rally_point", {holder_id=h2, x=1, y=1}}, {"set_rally_point", {holder_id=h1, x=9999, y=9999}},
    {"move_hero", {}}, {"move_hero", {hero_id=-1, x=1, y=1}}, {"move_hero", {x=-900, y=-900}},
    {"move_hero", {near_tower="T404"}}, {"move_hero", {near_tower="T"..h1, offset="left"}},
    {"move_hero", {near_tower="T"..h1, offset="front", path_index=99}},
    {"cast_ability", {}}, {"cast_ability", {ability_id="nope"}}, {"cast_ability", {slot=9, x=1, y=1}},
    {"cast_ability", {slot=1}}, {"cast_ability", {slot=1, x=-900, y=-900}}, {"cast_ability", {slot=2, x=-900, y=-900}},
    {"click_entity", {}}, {"click_entity", {entity_id=-1}}, {"click_entity", {entity_id=hero.id}},
    {"click_entity", {entity_id=hero.id, clicks=0}}, {"click_entity", {holder_id="none"}}, {"click_entity", {holder_id=h1}},
    {"buy_tower_soldier", {holder_id="none"}}, {"buy_tower_soldier", {holder_id=h1}},
    {"buy_tower_attack", {holder_id="none"}}, {"buy_tower_attack", {holder_id=h2}},
    {"point_tower", {}}, {"point_tower", {holder_id="none", x=1, y=1}}, {"point_tower", {holder_id=h2, x=1, y=1}},
    {"send_next_wave"}, {"dismiss_notification"},
    {"get_events", {ack_seq=-1}}, {"get_events", {event_epoch=-1}},
    {"nope"},
}
for _,t in ipairs(tests) do step(t[1], t[2]) end
store.waves_finished = true
step("send_next_wave", nil, "last wave out")
store.waves_finished = false
store.player_gold = 0
step("build_tower", {holder_id=h3, template="tower_build_archer"}, "no gold")
step("upgrade_tower", {holder_id=h1}, "no gold")
store.player_gold = 5000
store.level.locked_towers = {"tower_build_archer"}
step("build_tower", {holder_id=h3, template="tower_build_archer"}, "locked")
store.level.locked_towers = nil
local slot = at(h3)
local open_slot = slot.tower_holder
slot.tower_holder = {blocked=true}
step("build_tower", {holder_id=h3, template="tower_build_archer"}, "blocked holder")
slot.tower_holder = open_slot
at(h2).tower.blocked = true
for _,cmd in ipairs({"upgrade_tower","sell_tower","buy_tower_power","set_rally_point","click_entity"}) do
    step(cmd, {holder_id=h2, power="x", x=1, y=1}, "blocked tower")
end
at(h2).tower.blocked = false
hero.health.dead = true
step("move_hero", {x=1, y=1}, "dead hero")
store.entities[hero.id] = nil
step("move_hero", {x=1, y=1}, "no hero")
for _,mode in ipairs({"locked","cooldown","mystery"}) do
    gui.power_1.mode = mode
    step("cast_ability", {slot=1, x=1, y=1}, "ability "..mode)
end
gui.power_1 = nil
step("cast_ability", {slot=1, x=1, y=1}, "no button")
out.errors = log

-- The shared gate, once per write command and reason.
log = {}
local storage = require("storage")
local function gate(label)
    for _,cmd in ipairs(COMMANDS) do step(cmd, {paused=true}, label) end
end
gui.restart_game = function() end
for _,slot in ipairs({1, 2, "3"}) do storage.active_slot_idx = slot; gate("slot "..tostring(slot)) end
storage.active_slot_idx = nil; gate("slot nil")
storage.active_slot_idx = 3
gui.pauseview.hidden = false; gate("pause menu"); gui.pauseview.hidden = true
gui.manual_gui_hide = true; gate("cutscene"); gui.manual_gui_hide = false
bridge.pending_restart = false
store.game_outcome = {victory=true, stars=3, lives_left=20}; gate("outcome"); store.game_outcome = nil
director.active_item = {item_name="map"}; gate("map"); director.active_item = game
bridge.pending_restart = false
out.gates = {}
for _,r in ipairs(log) do
    local e = r.reply.error or {code="OK"}
    out.gates[r.label] = out.gates[r.label] or {}
    out.gates[r.label][r.cmd] = e.code .. ": " .. tostring(e.message)
end

out.wire = {}
for _,line in ipairs({"{bad", "[]", '{"id":7}', '{"id":8,"cmd":"nope"}', string.rep("x", 65537)}) do
    out.wire[#out.wire+1] = {sent=line:sub(1,30), reply=_REAL_JSON.decode(bridge.process_line(line))}
end
out.idle = nil
return _REAL_JSON.encode(out)
"""


class TestMCPSurface(unittest.TestCase):
    def test_tools_and_instructions(self):
        mcp, _ = create_server(session=TacticalSession())
        tools = asyncio.run(mcp.list_tools())
        assert_snapshot(self, "mcp_tools.json", {
            "instructions": mcp.instructions,
            "tools": [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools],
        })


class TestBridgeReplies(unittest.TestCase):
    def test_state_and_write_receipts(self):
        for gid in GAMES:
            data = native(gid, _BATTLEFIELD + _WRITES)
            for part in ("idle", "busy", "card", "writes"):
                with self.subTest(gid=gid, part=part):
                    assert_snapshot(self, f"{gid}_{part}.json", without_game_prose(data[part]))

    def test_error_texts_and_write_gates(self):
        commands = "local COMMANDS = {" + ", ".join(f'"{c}"' for c in sorted(ALLOWED_ACT_COMMANDS)) + "}\n"
        for gid in GAMES:
            with self.subTest(gid=gid):
                assert_snapshot(self, f"{gid}_errors.json", without_game_prose(
                    native(gid, commands + _BATTLEFIELD + _ERRORS)))


if __name__ == "__main__":
    unittest.main()
