"""Cold tower inspection against the installed games' native paths and attack ellipses."""

import tempfile
import unittest
from unittest.mock import Mock

from mcp_bridge.session import TacticalSession
from tactics.topology import analyze_tower_upgrade_ranges
from tests.support.luajit import L02_ROSTER, native


_L10 = """
level_paths(10)
local slots={}
for _,v in ipairs(require("data.levels.level10_data").entities_list) do
    local id=v["tower.holder_id"]
    if id and (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN) then
        local t=spawn(v.template)
        t.pos,t.tower.holder_id=v.pos,id
        slots[id]=t
    end
end
local function build(id,name)
    local old,t=slots[id],spawn(name)
    store.entities[old.id]=nil
    t.pos,t.tower.holder_id=old.pos,id
    slots[id]=t
end
"""


def option(tower, name):
    return next(o for o in tower["build_options"] if o["target_template"] == name)


class PartialPaths(unittest.TestCase):
    def test_l10_build_upgrade_and_current(self):
        empty, first, second = native("kr1", _L10 + """
local function inspect() return call("get_state",{tower_details=true}) end
local empty=inspect()
build("10","tower_archer_1")
build("11","tower_archer_1")
local first=inspect()
build("10","tower_archer_2")
build("11","tower_archer_2")
return _REAL_JSON.encode({empty,first,inspect()})
""")
        def analysis(st, slot):
            tower = next(t for t in st["towers"] if t["holder_id"] == slot)
            return analyze_tower_upgrade_ranges(tower, st["paths"])

        for slot, expected in (("9", [1]), ("10", [1]), ("12", [2])):
            result = analysis(empty, slot)
            self.assertEqual(option(result, "tower_archer_1")["partial_paths"], expected)
            self.assertNotIn("partial_paths", option(result, "tower_barrack_1"))
            self.assertNotIn("current_partial_paths", result)
        self.assertEqual(analysis(first, "10")["current_partial_paths"], [1])
        self.assertNotIn("partial_paths", analysis(first, "10")["upgrade_options"][0])
        self.assertNotIn("current_partial_paths", analysis(second, "10"))
        self.assertEqual(analysis(first, "11")["upgrade_options"][0]["partial_paths"], [1])
        self.assertEqual(analysis(second, "11")["current_partial_paths"], [1])

    def test_native_paths_and_card_only_reads(self):
        for game, slot, expected in (("kr2", "05", [1, 2]), ("kr3", "20", [6])):
            with self.subTest(game=game):
                hot, card, detail = native(game, L02_ROSTER + """
local hot=call("get_state")
local card=call("get_state",{tower_details=true,cards_only=true})
local detail=call("get_state",{tower_details=true,holder_id="%s"})
return _REAL_JSON.encode({hot,card,detail})
""" % slot)
                self.assertEqual(hot["paths"], detail["paths"])
                self.assertEqual(card["paths"], detail["paths"])
                self.assertNotIn("partial_paths", str(hot))
                self.assertNotIn("partial_paths", str(card))
                tower, = [t for t in detail["towers"] if "partial_paths" in str(t)]
                self.assertEqual(tower["holder_id"], slot)
                self.assertEqual(option(tower, "tower_archer_1")["partial_paths"], expected)

    def test_kr1_l07_portal_excludes_last_node(self):
        # The parallel track first enters this ellipse at node 81, after pickup.
        before, after = native("kr1", """
level_paths(7)
local t=spawn("tower_archer_1")
t.pos,t.tower.holder_id={x=214,y=617},"5"
local function inspect()
    local st=call("get_state",{tower_details=true})
    return {st.paths[2].node_count,st.towers[1].partial_paths}
end
local before=inspect()
local portal=spawn("tunnel")
portal.tunnel.pick_pi,portal.tunnel.place_pi=2,4
local ok,err=coroutine.resume(coroutine.create(portal.main_script.update),portal,store)
assert(ok,err)
return _REAL_JSON.encode({before,inspect()})
""")
        self.assertEqual(before, [81, [3]])
        self.assertEqual(after, [80, [2, 3]])

    def test_kr3_offset_active_paths_and_track_count(self):
        holder = native("kr3", """
level_paths(2)
local t=spawn("tower_holder")
t.pos,t.tower.holder_id={x=500,y=400},"31"
-- P1's second track is inside at the holder's +12, outside at the rock thrower's +10.
-- P2 is single-track, P5 inactive, P6/P7 truncate before the only matching node.
local c,edge,far={x=500,y=410},{x=500,y=516},{x=680,y=410}
P.paths={{{c},{edge}},{{c}},{{c},{c}},{{far},{c}},{{c},{far}},
         {{c,c},{far,c}},{{far,c},{far,far}},{{c},{far},{far}}}
P.path_end_node={1,1,1,1,1,1,1,1}
P.path_connections={}
P.is_path_active=function(_,pi) return pi~=5 end
return _REAL_JSON.encode(call("get_state",{tower_details=true}).towers[1])
""")
        self.assertEqual(option(holder, "tower_rock_thrower_1")["partial_paths"], [1, 6, 8])
        self.assertEqual(option(holder, "tower_archer_1")["partial_paths"], [6, 8])

    def test_kr2_deployed_mech_and_blocked_tower(self):
        st, blocked = native("kr2", """
level_paths(2)
local t=spawn("tower_mech")
t.pos,t.tower.holder_id={x=900,y=700},"99"
local mech=spawn(t.barrack.soldier_type)
t.barrack.soldiers[1]=mech
mech.pos={x=491,y=352}
local live=call("get_state",{tower_details=true})
t.tower.blocked=true
return _REAL_JSON.encode({live,call("get_state",{tower_details=true}).towers[1]})
""")
        live = analyze_tower_upgrade_ranges(st["towers"][0], st["paths"])
        self.assertEqual(live["current_partial_paths"], [1, 2])
        self.assertNotIn("partial_paths", str(blocked))

    def test_only_reconciled_warnings_reach_inspect(self):
        st = native("kr1", _L10 + """
build("10","tower_archer_1")
return _REAL_JSON.encode(call("get_state",{tower_details=true}))
""")
        tower = next(t for t in st["towers"] if t["holder_id"] == "10")
        tower["partial_paths"] = [99, 1, 1]
        tower["upgrade_options"][0]["partial_paths"] = [99]
        st["event_seq"] = 0
        with tempfile.TemporaryDirectory() as tmp:
            session = TacticalSession(data_dir=tmp)
            session._client = Mock()
            session._client.get_state.return_value = st
            session._client.get_events.return_value = dict(events=[], event_epoch=st["event_epoch"])
            single = session.inspect(target="tower", holder_id="T10")
            rows = session.inspect(target="tower")["towers"]
            digest, _ = session.observe()
        self.assertNotIn("partial_paths", str(digest))
        self.assertNotIn("partial_paths", str(single["tower"]))
        result = single["upgrade_analysis"]
        self.assertEqual(result["current_partial_paths"], [1])
        self.assertNotIn("partial_paths", result["upgrade_options"][0])
        self.assertEqual(result, next(t for t in rows if t["holder_id"] == "10")["upgrade_analysis"])
        self.assertEqual(tower["partial_paths"], [99, 1, 1])
