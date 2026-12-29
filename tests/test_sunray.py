"""Offline point attacks driven by the installed tower coroutines and animation clocks."""

import tempfile
import unittest
from unittest.mock import Mock

from mcp_bridge.session import TacticalSession
from tactics.advisor import summarize_state
from tactics.bridge_client import BridgeCommandError
from tactics.topology import attack_ellipses
from tests.support.luajit import ENEMY_ON_PATH, SPRITE_FRAMES, native


_SUN = ENEMY_ON_PATH + """
level_paths(9)
store.tick_length=1/60
store.player_gold=400
store.wave_group_number=1
local t
for _,v in ipairs(require("data.levels.level09_data").entities_list) do
    if v.template=="tower_sunray" then
        t=spawn(v.template)
        t.pos=v.pos
        t.tower.holder_id=v["tower.holder_id"]
        t.tower.default_rally_pos=v["tower.default_rally_pos"]
    end
end
assert(t.tower.holder_id=="71")
require("achievements").inc_check=function(self,name) assert(name=="SUN_BURNER") end
""" + SPRITE_FRAMES + """
local co=coroutine.create(t.main_script.update)
local shots={}
simulation.queue_insert_entity=function(self,e)
    if e.template_name=="ray_sunray" then
        shots[#shots+1]={level=e.bullet.level,target=e.bullet.target_id}
    end
end
simulation.do_tick=function()
    tick()
    assert(coroutine.resume(co,t,store))
    frames(t,"tower")
end
local function advance(n) for i=1,n do simulation.do_tick() end end
local function buy() return send("buy_tower_power",{holder_id="71",power="ray"}) end
local function fire(p) return send("point_tower",{holder_id="71",x=p.x,y=p.y}) end
local function inspect() return call("get_state",{tower_details=true,holder_id="71"}) end
local function detail() return inspect().towers[1] end
advance(1)
"""


class PointTowers(unittest.TestCase):
    def session(self, state, events):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        session = TacticalSession(data_dir=tmp.name, poll_interval=0)
        self.addCleanup(session.close)
        session._client = Mock()
        session._client.get_state.return_value = state
        session._client.get_events.side_effect = lambda since_seq, **kw: {
            **events, "events": [e for e in events["events"] if e["seq"] > since_seq],
        }
        return session

    def test_every_rank_waits_for_native_ready_animation(self):
        states = native("kr1", _SUN + """
local e=enemy("enemy_troll",60)
assert(fire(e.pos).error.code=="POWER_LOCKED")
local out={call("get_state")}
for level=1,4 do
    local receipt=buy().data
    assert(receipt.cost==100 and receipt.new_level==level)
    assert(not receipt.tower.special_options[1].ready)
    -- Starting with rank 2, the native allowed flag remains true while replaying ready_start.
    if level>1 then assert(t.user_selection.allowed) end
    for i=1,21 do
        local tower=detail()
        assert(not tower.aim_points and not tower.special_options[1].ready)
        assert(fire(e.pos).error.code=="ON_COOLDOWN" and not t.user_selection.new_pos)
        advance(1)
    end
    assert(detail().special_options[1].ready)
    out[#out+1]=call("get_state")
end
assert(buy().error.code=="POWER_MAXED")
assert(store.player_gold==0 and #shots==0)
return _REAL_JSON.encode(out)
""")
        for rank, state in enumerate(states):
            tower = summarize_state(state)["towers"][0]
            self.assertEqual(tower["sorcerers"], f"{rank}/4")
            self.assertEqual(tower["zone"], "manual")
            self.assertEqual(tower["paths"], [])
            self.assertEqual(attack_ellipses(state["towers"]), [])
            self.assertNotIn("aim_points", state["towers"][0])
            action = tower["special_actions"][0]
            self.assertEqual((action["ready"], action["price"]), (rank > 0, 0))
            if rank:
                self.assertEqual(state["towers"][0]["special_options"][0]["cooldown_total"], 22 - 3 * rank)
            else:
                self.assertNotIn("cooldown_total", state["towers"][0]["special_options"][0])
        self.assertNotIn("affordable_powers", tower)

    def test_cold_clicks_bounded_in_order_and_native_flyer_target(self):
        data = native("kr1", _SUN + """
store.player_gold=100
local g=enemy("enemy_gargoyle",140)
for i=1,8 do enemy("enemy_troll",140-7*i) end
for i=1,80 do enemy("enemy_troll",81-i) end
assert(buy().ok)
advance(25)
local hot=call("get_state")
local cold=inspect()
assert(not call("get_state",{tower_details=true,holder_id="other"}).towers[1].aim_points)
local points=cold.towers[1].aim_points
assert(#points==5 and points[1].id==g.id)
local seen={}
for _,p in ipairs(points) do
    assert(t.user_selection.can_select_point_fn(t,p.x,p.y,store).id==p.id)
    assert(not seen[p.id])
    seen[p.id]=true
end
assert(fire(g.pos).error.code=="INVALID_TARGET_POS")
assert(fire(points[1]).ok)
advance(10)
assert(#shots==1 and shots[1].target==g.id)
return _REAL_JSON.encode({hot=hot,cold=cold,events=call("get_events")})
""")
        session = self.session(data["hot"], data["events"])
        digest = session.observe()[0]["towers"][0]
        self.assertNotIn("aim_points", data["hot"]["towers"][0])
        self.assertEqual(digest["sorcerers"], "1/4")
        self.assertEqual(digest["next_upgrades"], [{"power": "ray", "price": 100, "need": 100}])
        session._client.get_state.return_value = data["cold"]
        inspected = session.inspect(target="tower", holder_id="T71")
        session._client.get_state.assert_called_with(allow_wave_peek=False, tower_details=True, holder_id="71")
        tower = inspected["tower"]
        self.assertEqual(tower["manual_target"], "enemy")
        self.assertNotIn("range", tower["card"])
        self.assertEqual(inspected["topology"]["effective_range"], 0)
        ray = tower["card"]["powers"]["ray"]
        self.assertEqual(ray["prices"], [100] * 4)
        self.assertEqual(ray["stats"]["range"], 2000)
        self.assertEqual(ray["stats"]["cooldown_sec"], [19, 16, 13, 10])
        self.assertTrue(ray["descriptions"])
        points = tower["aim_points"]
        order = [e["id"] for e in data["cold"]["enemies"]]
        self.assertEqual(len(points), 5)
        self.assertEqual([p["id"] for p in points], order[:5])

    def test_overlapping_click_rects_and_missing_enemy_callback(self):
        data = native("kr1", _SUN + """
local g=enemy("enemy_gargoyle",90)
local ground=enemy("enemy_troll",89)
assert(buy().ok)
advance(25)
-- The flyer's origin actually selects a *different* enemy in this crowd.
assert(t.user_selection.can_select_point_fn(t,g.pos.x,g.pos.y,store)==ground)
local aim=detail().aim_points[1]
assert(aim.id==g.id and t.user_selection.can_select_point_fn(t,aim.x,aim.y,store)==g)
t.user_selection.can_select_point_fn=nil
local tower=detail()
assert(not tower.aim_points and not tower.special_options[1].ready)
return _REAL_JSON.encode({tower.special_options[1].reason,fire(aim).error.code})
""")
        self.assertEqual(data, ["ACTION_UNAVAILABLE", "ACTION_UNAVAILABLE"])

    def test_consumed_point_cannot_be_queued_for_the_next_charge(self):
        data = native("kr1", _SUN + """
enemy("enemy_troll",60)
enemy("enemy_gargoyle",90)
assert(buy().ok)
advance(25)
local state=inspect()
local points=state.towers[1].aim_points
local first=fire(points[1])
assert(t.user_selection.allowed and not t.user_selection.new_pos)
assert(not detail().aim_points)
local second=fire(points[2])
assert(not t.user_selection.new_pos)
advance(1200)
assert(detail().special_options[1].ready and #shots==1)
assert(shots[1].target==points[1].id and store.player_gold==300)
return _REAL_JSON.encode({state=state,first=first,second=second,events=call("get_events")})
""")
        session = self.session(data["state"], data["events"])
        points = data["state"]["towers"][0]["aim_points"]
        error = data["second"]["error"]
        session._client.request.side_effect = [
            data["first"]["data"], BridgeCommandError(error["code"], error["message"], detail=error["detail"]),
        ]
        result = session.act([dict(cmd="point_tower", holder_id="71", x=p["x"], y=p["y"]) for p in points])
        self.assertEqual((result["executed_count"], result["error"]["code"]), (1, "ON_COOLDOWN"))
        receipt = result["results"][0]["data"]
        self.assertTrue(receipt["settled"])
        option = receipt["tower"]["special_options"][0]
        self.assertFalse(option["ready"])
        self.assertEqual(option["cooldown_remaining"], 19)

    def test_unconsumed_point_cannot_be_overwritten(self):
        data = native("kr1", _SUN + """
enemy("enemy_troll",60)
enemy("enemy_gargoyle",90)
assert(buy().ok)
advance(25)
local points=detail().aim_points
local run=simulation.do_tick
simulation.do_tick=tick  -- Simulate a delayed coroutine for the two receipt ticks.
local first=fire(points[1])
local pending=t.user_selection.new_pos
assert(pending and not detail().aim_points)
local second=fire(points[2])
assert(pending==t.user_selection.new_pos)
simulation.do_tick=run
advance(15)
assert(#shots==1 and shots[1].target==points[1].id)
return _REAL_JSON.encode({first,second})
""")
        self.assertFalse(data[0]["data"]["settled"])
        option = data[0]["data"]["tower"]["special_options"][0]
        self.assertEqual((option["ready"], option["reason"]), (False, "TOWER_BUSY"))
        self.assertEqual(data[1]["error"]["code"], "TOWER_BUSY")

    def test_upgrade_during_cooldown_requires_a_fresh_order(self):
        shots = native("kr1", _SUN + """
local e=enemy("enemy_troll",60)
assert(buy().ok)
advance(25)
assert(fire(e.pos).ok)
assert(fire(e.pos).error.code=="ON_COOLDOWN")
advance(60)
assert(detail().special_options[1].cooldown_remaining>17)
assert(buy().ok)
advance(10)
assert(fire(e.pos).error.code=="ON_COOLDOWN")
advance(15)
assert(detail().special_options[1].ready and #shots==1)
assert(fire(e.pos).ok)
advance(10)
return _REAL_JSON.encode(shots)
""")
        self.assertEqual([s["level"] for s in shots], [1, 2])

    def test_neptune_native_point_is_still_a_ground_target(self):
        data = native("kr2", SPRITE_FRAMES + """
level_paths(2)
local t=spawn("tower_neptune")
t.tower.holder_id="30"
t.pos=P.paths[1][1][35]
local co=coroutine.create(t.main_script.update)
local shots={}
simulation.queue_insert_entity=function(self,e) shots[#shots+1]=e.template_name end
simulation.do_tick=function()
    tick()
    assert(coroutine.resume(co,t,store))
    frames(t)
end
for i=1,10 do simulation.do_tick() end
local st=call("get_state",{tower_details=true,holder_id="30"})
local p=P.paths[1][1][55]
local function fire() return send("point_tower",{holder_id="30",x=p.x,y=p.y}) end
local first=fire()
local second=fire()
assert(t.user_selection.new_pos==nil)
for i=1,920 do simulation.do_tick() end
assert(#shots==1 and call("get_state").towers[1].special_options[1].ready)
assert(fire().ok)
return _REAL_JSON.encode({st,first,second,shots})
""")
        state, first, second, shots = data
        self.assertEqual(state["enemies"], [])
        tower = state["towers"][0]
        self.assertNotIn("manual_target", tower)
        self.assertNotIn("aim_points", tower)
        self.assertNotIn("sorcerers", summarize_state(state)["towers"][0])
        self.assertTrue(tower["special_options"][0]["ready"])
        self.assertTrue(first["data"]["settled"])
        self.assertEqual(shots, ["ray_neptune", "ray_neptune"])
        self.assertEqual(second["error"]["code"], "ON_COOLDOWN")
