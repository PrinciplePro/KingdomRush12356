"""Decision timing and sparse move suggestions using the installed game VMs offline."""

import unittest
from copy import deepcopy

from mcp_bridge.session import DEFAULT_PAUSE_ON_EVENTS
from tactics.advisor import summarize_state
from tests.support.luajit import GAMES, native


# Selected L06 positions, not a replay. Only the actor being tested and nearby towers are instantiated.
_L06 = """
level_paths(6)
store.wave_group_number=8
local level=require("data.levels.level06_data")
local lineup={["12"]="tower_barrack_2", ["9"]="tower_engineer_2", ["10"]="tower_engineer_2",
              ["14"]="tower_ranger", ["8"]="tower_mage_1"}
local tw={}
for _,v in ipairs(level.entities_list) do
    local slot=v["tower.holder_id"]
    if lineup[slot] and (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN) then
        local t=spawn(lineup[slot])
        t.pos,t.tower.holder_id=v.pos,slot
        t.tower.default_rally_pos=v["tower.default_rally_pos"]
        tw[tonumber(slot)]=t
    end
end
tw[12].barrack.rally_pos={x=512,y=556}
local h=spawn("hero_alleria")
h.hero.level,h.hero.xp=1,0
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
h.pos={x=460,y=600}
h.nav_rally.pos=h.pos
"""

_IDLE = """
local e=spawn("enemy_bandit")
e.health.hp=e.health.hp_max
e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=3,1,98
e.pos={x=189.75,y=421.29}
call("get_state")
store.tick_ts=store.tick_ts+19
"""

# Run the real attack coroutine and health system. Stand in for animation and projectile travel.
_SHOT = """
local a=spawn("enemy_shadow_archer")
a.nav_path.pi,a.nav_path.spi,a.nav_path.ni=2,1,103
a.pos=P.paths[2][1][103]
a.health.hp=a.health.hp_max
local m=spawn(tw[12].barrack.soldier_type)
m.health.hp=m.health.hp_max
m.pos=tw[12].barrack.rally_pos
tw[12].barrack.soldiers={m}
local su,u=require("script_utils"),require("utils")
local health=require("systems").health
local arrow
simulation.queue_insert_entity=function(s,e) arrow=e.bullet end
u.animation_name_facing_point=function() return "shoot",false,1 end
u.animation_start=function() end
u.animation_finished=function() return true end
local function fire(target)
    assert(su.can_range_soldier(store,a,target))
    arrow=nil
    local co=coroutine.create(function() su.y_enemy_range_attacks(store,a,target) end)
    for i=1,20 do
        assert(coroutine.resume(co))
        if coroutine.status(co)=="dead" then break end
        tick()
    end
    assert(arrow and arrow.target_id==target.id)
    for i=1,math.ceil(arrow.flight_time/store.tick_length) do tick() end
    store.damage_queue={su.create_bullet_damage(arrow,target.id,arrow.source_id)}
    health:on_update(store.tick_length,store.tick_ts,store)
    assert(target.regen.last_hit_ts==store.tick_ts)
end
fire(m)
"""


class TestPositioning(unittest.TestCase):
    def test_default_flag_once_including_concurrent_life_loss(self):
        self.assertIn("next_wave_ready", DEFAULT_PAUSE_ON_EVENTS)
        for gid in GAMES:
            with self.subTest(game=gid):
                events = native(gid, """
store.wave_group_total=17
store.next_wave_group_ready={group_idx=1, interval=0, waves={}}
assert(call("get_state").auto_pause_config.next_wave_ready)
simulation.do_tick=function()
    tick()
    if store.send_next_wave then
        store.send_next_wave, store.next_wave_group_ready=nil,nil
        store.wave_group_number=store.wave_group_number+1
    end
end
local function step(reason)
    call("configure_auto_pause",{enabled=true, clear_last=true})
    call("set_paused",{paused=false})
    tick()
    bridge:update(store.tick_length)
    assert(not bridge.last_error,bridge.last_error)
    assert(store.paused==(reason~=nil),tostring(reason))
    if reason then assert(bridge.tracker.last_auto_pause.reason==reason) end
    assert(not store.send_next_wave)
end
step()
call("set_paused",{paused=true})
for n=2,17 do
    assert(call("send_next_wave").settled)
    step()
    store.next_wave_group_ready={group_idx=n, interval=900, waves={}}
    if n==8 then store.lives=store.lives-1 end
    step(n==8 and "life_lost" or "next_wave_ready")
    assert(store.wave_group_number==n-1)
    step()
    call("set_paused",{paused=true})
end
return _REAL_JSON.encode(call("get_events").events)
""")
                flags = [e["data"]["wave_number"] for e in events if e["type"] == "next_wave_ready"]
                self.assertEqual(flags, list(range(2, 18)))

    def test_covered_hero_move_and_safety_vetoes(self):
        st = native("kr1", _L06 + _IDLE + 'return _REAL_JSON.encode(call("get_state"))')
        hint = summarize_state(st)["position_hint"]
        self.assertEqual(hint["reason"], "idle_xp")
        self.assertIn("T8", hint["covered_by"])
        self.assert_move(_IDLE, hint)
        for changes in ({"state": "moving"}, {"state": "engaged"}, {"hp": 210}, {"is_clone": True},
                        {"dead": True}, {"progression": {"can_level_in_stage": False}},
                        {"idle_sec": 7.9, "xp_stalled_sec": 0}, {"pos": {"x": 290, "y": 430}}):
            with self.subTest(hero=changes):
                hero = {**st["heroes"][0], **changes}
                self.assertNotIn("position_hint", summarize_state({**st, "heroes": [hero]}))
        for changes in ({"active_slot_idx": 1}, {"paused": False}, {"gui_hidden": True}, {"towers": []},
                        {"last_auto_pause": {"reason": "new_enemy_type"}, "other_pause_reasons": ["leak_danger"]},
                        {"last_auto_pause": {"reason": "leak_danger"}}):
            with self.subTest(state=changes):
                self.assertNotIn("position_hint", summarize_state({**st, **changes}))
        for changes in ({"is_boss": True}, {"lives_cost": 3}, {"nodes_to_goal": 12}, {"ranged": True}):
            with self.subTest(enemy=changes):
                enemy = {**st["enemies"][0], **changes}
                self.assertNotIn("position_hint", summarize_state({**st, "enemies": [enemy]}))
        recent = [{"cmd": "move_hero", "tick_ts": st["battle"]["tick_ts"] - 11.9}]
        self.assertNotIn("position_hint", summarize_state(st, actions=recent))
        recent[0]["tick_ts"] = st["battle"]["tick_ts"] - 12
        self.assertIn("position_hint", summarize_state(st, actions=recent))
        pack = [{**st["enemies"][0], "id": i} for i in range(4)]
        self.assertNotIn("position_hint", summarize_state({**st, "enemies": pack}))

    def assert_move(self, scene, hint):
        order = hint["order"]
        cmd = order["cmd"]
        params = ",".join(f"{k}={v!r}" for k, v in order.items() if k != "cmd")
        result = native("kr1", _L06 + scene + f'return _REAL_JSON.encode(call("{cmd}",{{{params}}}))')
        self.assertEqual(result["rally_pos"], {k: order[k] for k in ("x", "y")})

    def test_native_ranged_target_limits_at_existing_stops(self):
        for gid in GAMES:
            with self.subTest(game=gid):
                self.assertTrue(native(gid, """
local t=spawn("tower_barrack_1")
t.tower.holder_id="09"
local m=spawn(t.barrack.soldier_type)
t.barrack.soldiers={m}
m.pos={x=95,y=0}
m.regen.last_hit_ts=store.tick_ts-1
m.health.hp=10
local a=spawn(({kr1="enemy_shadow_archer",kr2="enemy_desert_archer",kr3="enemy_dark_spitters"})[KR_GAME])
a.pos={x=0,y=0}
a.ranged.attacks[1].ts=store.tick_ts-1.8
local function exposed() return call("get_state").towers[1].ranged_threat_id==a.id end
assert(exposed())
m.pos.x=1
assert(not exposed())
m.pos.x=a.ranged.attacks[1].max_range+1
assert(not exposed())
m.pos.x=95
store.paused=false
assert(not exposed())
return _REAL_JSON.encode(true)
"""))

    def test_shadow_archer_pressure_releases_and_respects_blockers(self):
        result = native("kr1", _L06 + _SHOT + """
local out={hurt=call("get_state")}
local guard=spawn(tw[12].barrack.soldier_type)
tw[12].barrack.soldiers[2]=guard
local e=spawn("enemy_bandit")
e.enemy.blockers={guard.id}
e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=1,1,95
e.pos=P.paths[1][1][95]
out.holding=call("get_state")
store.entities[e.id]=nil
a.unit.is_stunned=true
out.stunned=call("get_state")
a.unit.is_stunned=false
a.ranged.attacks[1].ts=0
out.no_shot=call("get_state")
store.tick_ts=store.tick_ts+4
a.ranged.attacks[1].ts=store.tick_ts
out.old_hit=call("get_state")
return _REAL_JSON.encode(out)
""")
        hurt = result.pop("hurt")
        self.assertEqual(hurt["enemies"][0]["ranged_range"], 145)
        hint = summarize_state(hurt)["position_hint"]
        self.assertEqual((hint["reason"], hint["order"]["holder_id"]), ("ranged_pressure", "12"))
        self.assertIn("T14", hint["covered_by"])
        self.assert_move(_SHOT, hint)
        for name, state in result.items():
            with self.subTest(name=name):
                self.assertFalse(any(t.get("ranged_threat_id") for t in state["towers"]))
                self.assertNotIn("position_hint", summarize_state(state))
        exposed = deepcopy(hurt)
        next(t for t in exposed["towers"] if t["holder_id"] == "14")["blocked"] = True
        self.assertNotIn("position_hint", summarize_state(exposed))
        recent = [{"cmd": "set_rally_point", "tick_ts": hurt["battle"]["tick_ts"]}]
        self.assertNotIn("position_hint", summarize_state(hurt, actions=recent))

    def test_hero_can_pull_back_when_under_fire(self):
        scene = _SHOT + """
store.tick_ts=store.tick_ts+4
h.pos,h.health.hp=m.pos,150
h.nav_rally.pos=h.pos
fire(h)
"""
        st = native("kr1", _L06 + scene + 'return _REAL_JSON.encode(call("get_state"))')
        hint = summarize_state(st)["position_hint"]
        self.assertEqual((hint["reason"], hint["order"]["hero_id"]), ("ranged_pressure", st["heroes"][0]["id"]))
        self.assert_move(scene, hint)
        st["heroes"][0]["hp"] = st["heroes"][0]["hp_max"] - 20
        self.assertNotIn("position_hint", summarize_state(st))
