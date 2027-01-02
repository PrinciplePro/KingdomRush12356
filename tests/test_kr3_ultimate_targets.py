"""KR3 hero spell rejection diagnostics against the shipped target predicates."""

import unittest

from tests.support.kr3_ultimate import ultimate
from tests.support.luajit import native


_SETUP = """
local results={}
local function reject(label,p)
    assert(not ut:can_fire_fn(p.x,p.y,store),label)
    local reply=send("cast_ability",{ability_id="power_3",x=p.x,y=p.y})
    assert(not reply.ok and not cast and btn.mode=="default",label)
    assert(reply.error.detail.receipt.tick==store.tick,label)
    results[label]=reply.error
end
local function accept(p)
    assert(ut:can_fire_fn(p.x,p.y,store))
    call("cast_ability",{ability_id="power_3",x=p.x,y=p.y})
    assert(cast and btn.mode=="cooldown")
end
"""


class TestUltimateTargets(unittest.TestCase):
    def check_targets(self, hero, script, expected="NO_VALID_ENEMY"):
        rows = native("kr3", ultimate(hero) + _SETUP + script + "\nreturn _REAL_JSON.encode(results)")
        self.assertTrue(rows)
        for label, error in rows.items():
            with self.subTest(hero=hero, target=label):
                self.assertEqual(error["code"], expected)
                self.assertEqual(error["detail"].get("reason"), expected.lower())
                self.assertEqual(error["detail"].get("controller_name"), f"hero_{hero}_ultimate")

    def test_rag_bad_point_precedes_enemy_search(self):
        self.check_targets("rag", """
-- L02 contains a pure land cell away from the rally path and a mixed
-- terrain cell close to it. Both are inside the spell radius of road.
local off={x=809,y=510}
local mixed={x=768,y=499}
assert(not P:valid_node_nearby(off.x,off.y,nil,NF_RALLY) and G:cell_is_only(off.x,off.y,TERRAIN_LAND))
assert(P:valid_node_nearby(mixed.x,mixed.y,nil,NF_RALLY) and not G:cell_is_only(mixed.x,mixed.y,TERRAIN_LAND))
-- Trace both the native gate and any diagnostic rechecks, preserving their results.
local node,land=P.valid_node_nearby,G.cell_is_only
function P:valid_node_nearby(x,y,d,flag)
    assert(d==nil and flag==NF_RALLY)
    return node(self,x,y,d,flag)
end
function G:cell_is_only(x,y,mask)
    assert(mask==TERRAIN_LAND)
    return land(self,x,y,mask)
end
reject("no node, no enemies",off)
reject("mixed terrain, no enemies",mixed)
enemy("enemy_gnoll_reaver",70)
reject("mixed terrain, enemy nearby",mixed)
accept(road)
""", "INVALID_TERRAIN")

    def test_rag_bad_enemy_terrain_is_a_target_rejection(self):
        self.check_targets("rag", """
reject("empty",road)
local fly=enemy("enemy_perython",70)
reject("flying",road)
store.entities[fly.id]=nil
local boss=enemy("enemy_gnoll_warleader",70)
assert(bit.band(boss.vis.flags,F_BOSS)~=0)
reject("boss",road)
store.entities[boss.id]=nil
local e=enemy("enemy_gnoll_reaver",70)
local bans=e.vis.bans
e.vis.bans=bit.bor(bans,F_RAGGIFY)
reject("immune to raggification",road)
e.vis.bans=bans
e.pos={x=768,y=499}
assert(not G:cell_is_only(e.pos.x,e.pos.y,TERRAIN_LAND))
-- Everything except S5771's enemy terrain predicate passes.
assert(require("utils").find_enemies_in_range(store.entities,road,0,ut.range,ut.vis_flags,ut.vis_bans))
reject("enemy on mixed terrain",road)
e.pos=road
accept(road)
""")

    def test_clickable_targets_require_valid_enemy_nodes_and_both_visibility_masks(self):
        for hero in ("regson", "lynn", "durax"):
            self.check_targets(hero, """
local e=enemy("enemy_gnoll_reaver",70)
e.ui.can_click=false
reject("unclickable",road)
e.ui.can_click=true
e.health.dead=true
reject("dead",road)
e.health.dead=false
e.vis.bans=ut.vis_flags
reject("immune to spell",road)
e.vis.bans=0
e.nav_path.ni=1
assert(not P:is_node_valid(1,1,NF_POWER_1))
reject("enemy on invalid node",road)
e.nav_path.ni=70
accept(road)
""")

    def test_flying_hit_offset_and_durax_ban(self):
        for hero in ("regson", "lynn", "durax"):
            self.check_targets(hero, """
local e=enemy("enemy_perython",70)
local hit={x=e.pos.x+e.unit.hit_offset.x,y=e.pos.y+e.unit.hit_offset.y}
reject("feet",e.pos)
if hero_name=="durax" then
    reject("flying hit point",hit)
else
    accept(hit)
end
""")
