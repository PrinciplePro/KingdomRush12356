"""KR3 hero spells against a lone native enemy, through damage and health systems."""

import unittest

from tests.support.kr3_ultimate import ultimate
from tests.support.luajit import SPRITE_FRAMES, native


# Keep the target on the cast node and the hero idle. Run only the controller
# and its attackers, so a normal hero shot cannot satisfy the damage check.
_INTERACTION = SPRITE_FRAMES + """
math.randomseed(5)
store.wave_group_number=1
store.damage_queue={}
local target=enemy(ground and "enemy_gnoll_reaver" or "enemy_perython",70)
assert((bit.band(target.vis.flags,F_FLYING)~=0)==not ground)
local initial=target.health.hp
local info=call("get_state").abilities[1]
assert(info.id=="power_3" and info.controller_name==sk.controller_name)
call("cast_ability",params)
local ctrl=assert(cast)

local health=require("systems").health
local actors={}
local function add(e)
    store.entities[e.id]=e
    if e.health then health:on_insert(e,store) end
    if e.main_script.insert then assert(e.main_script.insert(e,store)) end
    actors[#actors+1]={entity=e,co=coroutine.create(e.main_script.update)}
end
function simulation:queue_insert_entity(e)
    -- Arivan's direct area hit is independent of his secondary freeze and lightning.
    if ctrl.guards_template then assert(e.template_name==ctrl.guards_template) end
    if e.template_name==ctrl.guards_template or e.template_name==ctrl.entity then add(e) end
end
function simulation:queue_remove_entity(e)
    store.entities[e.id]=nil
end
add(ctrl)
local source,finished
for step=1,1200 do
    finished=true
    for i=1,#actors do
        local a=actors[i]
        if coroutine.status(a.co)~="dead" then
            finished=false
            assert(coroutine.resume(a.co,a.entity,store))
            if a.entity.render then frames(a.entity) end
        end
    end
    for _,d in ipairs(store.damage_queue) do
        assert(d.target_id==target.id and d.value>0)
        source=store.entities[d.source_id].template_name
    end
    health:on_update(store.tick_length,store.tick_ts,store)
    if not ground then assert(#target.enemy.blockers==0) end
    if source or finished then break end
    tick()
end
assert(source or finished,"spell scripts did not finish")
if ctrl.guards_template then
    assert(#actors-1==ctrl.guards_count[rank] and #actors>1)
    if ground then assert(#target.enemy.blockers>0) end
end
return _REAL_JSON.encode({reported=info.can_hit_air,source=source,lost=initial-target.health.hp})
"""


def interaction(hero, rank, *, ground=False):
    setup = ultimate(hero, rank) + f'local ground={str(ground).lower()}\n'
    return native("kr3", setup + _INTERACTION)


class TestUltimateAirInteractions(unittest.TestCase):
    def test_trigger_and_effect_masks_do_not_imply_reliable_air_coverage(self):
        for hero in ("phoenix", "lilith", "faustus"):
            for rank in (0, 3):
                with self.subTest(hero=hero, rank=rank):
                    info = native("kr3", ultimate(hero, rank) + """
local e=enemy("enemy_perython",70)
local U=require("utils")
local function eligible(range,flags,bans)
    local enemies=U.find_enemies_in_range(store.entities,road,0,range,flags,bans)
    return enemies and enemies[1]==e
end
local info=call("get_state").abilities[1]
call("cast_ability",params)
if hero_name=="phoenix" then
    local a=cast.aura
    assert(not eligible(a.radius,a.vis_flags,a.vis_bans))
    assert(eligible(a.radius,a.vis_flags,a.damage_vis_bans))
elseif hero_name=="lilith" then
    assert(cast.meteor_chance>0 and cast.meteor_chance<1)
    assert(not eligible(cast.angel_range,cast.angel_vis_flags,cast.angel_vis_bans))
    local b=E:get_template(cast.meteor_bullet).bullet
    assert(eligible(b.damage_radius,b.damage_flags,b.damage_bans))
else
    local dragon
    function simulation:queue_insert_entity(e) dragon=e end
    local co=coroutine.create(cast.main_script.update)
    assert(coroutine.resume(co,cast,store))
    local attack=assert(dragon).attacks.list[1]
    assert(not cast.entity and attack.disabled)
    local aura=E:get_template(attack.bullet).aura
    assert(eligible(aura.radius,aura.vis_flags,aura.vis_bans))
    assert(E:get_template(aura.mod).dps.damage_max>0)
end
return _REAL_JSON.encode(info)
""")
                    self.assertNotIn("can_hit_air", info)

    def test_direct_storm_and_spawned_drones_damage_a_lone_flier(self):
        for hero, source in (("arivan", "hero_arivan_ultimate"), ("wilbur", "drone_wilbur")):
            for rank in (0, 3):
                with self.subTest(hero=hero, rank=rank):
                    hit = interaction(hero, rank)
                    self.assertEqual(hit["source"], source)
                    self.assertGreater(hit["lost"], 0)
                    self.assertIs(hit.get("reported"), True)

    def test_guards_expire_without_hitting_air_but_block_and_damage_ground(self):
        for rank in (0, 3):
            with self.subTest(rank=rank):
                flight = interaction("elves_denas", rank)
                ground = interaction("elves_denas", rank, ground=True)
                self.assertEqual(ground["source"], "soldier_elves_denas_guard")
                self.assertGreater(ground["lost"], 0)
                self.assertNotIn("source", flight)
                self.assertEqual(flight["lost"], 0)
                self.assertIs(flight.get("reported"), False)
