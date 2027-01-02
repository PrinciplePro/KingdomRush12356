"""Paused, terrain-validated positioning and observed death effects."""

import unittest

from tactics.advisor import build_loadout_report, summarize_state
from tactics.positioning import _safe_distance, in_basic_range, position_hint
from tactics.topology import attack_ellipses, covering_towers
from tests.support.luajit import ENEMY_ON_PATH, SPRITE_FRAMES, native

# Selected L10 positions from the two runs. Real paths, grid and tower templates.
_L10 = ENEMY_ON_PATH + SPRITE_FRAMES + """
level_paths(10)
store.wave_group_number=9
local level=require("data.levels.level10_data")
local built={["9"]="tower_barrack_2",["14"]="tower_barrack_2",["12"]="tower_tesla",["13"]="tower_mage_3"}
local towers={}
for _,v in ipairs(level.entities_list) do
    local id=v["tower.holder_id"]
    if built[id] and (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN) then
        local t=spawn(built[id])
        t.pos,t.tower.holder_id=v.pos,id
        t.tower.default_rally_pos=v["tower.default_rally_pos"]
        towers[id]=t
    end
end
towers["9"].barrack.rally_pos={x=451,y=460}
towers["14"].barrack.rally_pos={x=609,y=613}
local h=spawn("hero_magnus")
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
h.pos={x=520,y=615}
h.nav_rally.pos=h.pos
local e=enemy("enemy_brigand",160)
e.pos=towers["9"].barrack.rally_pos
local guard=spawn(towers["9"].barrack.soldier_type)
guard.pos=e.pos
guard.health.hp=guard.health.hp_max
e.enemy.blockers={guard.id}
towers["9"].barrack.soldiers={guard}
local function state() return call("get_state") end
for i=1,11 do
    h.hero.xp=h.hero.xp+1
    state()
    store.tick_ts=store.tick_ts+1
end
"""

_BLAST = """
level_paths(2)
local e=enemy(name,50)
local live=call("get_state").enemies[1]
local h=spawn(e.death_spawns.name)
local hit=h.aura or h.bullet
local r=hit.radius or hit.damage_radius
h.pos={x=e.pos.x,y=e.pos.y}
e.health.dead=true
hit.source_id=e.id
if type(hit.damage_max)=="table" then
    hit.damage_min=hit.damage_min[store.level_difficulty]
    hit.damage_max=hit.damage_max[store.level_difficulty]
end
if h.nav_path then h.nav_path.pi,h.nav_path.spi,h.nav_path.ni=1,1,50 end
local targets={}
for i,delta in ipairs({{0,0},{0.99,0},{1.01,0},{0,0.69},{0,0.71},{0,0.9}}) do
    local m=spawn(E.entities.tower_barrack_1.barrack.soldier_type)
    m.health.hp=m.health.hp_max
    m.pos={x=h.pos.x+delta[1]*r,y=h.pos.y+delta[2]*r}
    targets[m.id]=i
end
store.damage_queue={}
local hits={}
local spawned=false
simulation.queue_damage=function(s,d) table.insert(store.damage_queue,d) end
simulation.queue_remove_entity=function() end
simulation.queue_insert_entity=function(_,v) if v and v.enemy then spawned=true end end
if h.main_script.insert then h.main_script.insert(h,store) end
local co=coroutine.create(h.main_script.update)
for i=1,90 do
    assert(coroutine.resume(co,h,store))
    if coroutine.status(co)=="dead" then break end
    if h.render then frames(h) end
    tick()
end
assert(coroutine.status(co)=="dead")
for _,d in ipairs(store.damage_queue) do
    if targets[d.target_id] then table.insert(hits,targets[d.target_id]) end
end
table.sort(hits)
return _REAL_JSON.encode({hits=hits,spawned=spawned,radius=r,enemy=live})
"""


def level10(extra=""):
    return native("kr1", _L10 + extra + '\nreturn _REAL_JSON.encode(state())')


class TestHeroPositions(unittest.TestCase):
    def test_two_rallies_and_teleport_across_lanes(self):
        for start in ("", "h.pos={x=350,y=720};h.nav_rally.pos=h.pos"):
            with self.subTest(start=start):
                st = level10(start)
                digest = summarize_state(st)
                h = st["heroes"][0]
                self.assertNotIn("move_candidates", str(digest))
                self.assertNotIn("move_candidates", str(build_loadout_report(st)))
                self.assertEqual(build_loadout_report(st)["heroes"][0]["combat_profile"]["ranged_min_range"], 50)
                self.assertEqual(digest["heroes"][0]["rallies_in_range"], [] if start else ["T14"])
                order = digest["position_hint"]["order"]
                self.assertEqual((order["x"], order["y"]), (530, 536.5))
                self.assertIn({"x": order["x"], "y": order["y"]}, h["move_candidates"])
                receipt = native("kr1", _L10 + start + """
return _REAL_JSON.encode(call("move_hero",{x=530,y=536.5}))
""")
                self.assertEqual(receipt["rally_pos"], {"x": 530, "y": 536.5})
                if start:
                    h["combat_profile"]["can_teleport"] = False
                    self.assertNotIn("position_hint", summarize_state(st))
                h["pos"] = receipt["rally_pos"]
                self.assertCountEqual(summarize_state(st)["heroes"][0]["rallies_in_range"], ["T9", "T14"])

    def test_uncovered_spawns_on_both_lanes_do_not_exhaust_move_budget(self):
        st, checked = native("kr1", _L10 + """
-- T9's rally and the blocked enemy coincide, so there is no midpoint.
store.entities[towers["14"].id]=nil
h.pos=P.paths[1][1][#P.paths[1][1]-2]
h.nav_rally.pos=h.pos
enemy("enemy_brigand",5)
local second=enemy("enemy_brigand",5)
second.nav_path.pi,second.pos=2,P.paths[2][1][5]
local checked,nearby={},P.valid_node_nearby
P.valid_node_nearby=function(self,x,y,...)
    checked[#checked+1]={x=x,y=y}
    return nearby(self,x,y,...)
end
return _REAL_JSON.encode({state(),checked})
""")
        fire = attack_ellipses(st["towers"])
        points = st["heroes"][0]["move_candidates"]
        self.assertTrue(checked)
        self.assertTrue(points)
        for p in checked + points:
            self.assertTrue(covering_towers(fire, p["x"], p["y"]), p)
        hint = position_hint(st, {})
        self.assertIsNotNone(hint)
        self.assertEqual(hint["enemy_id"], next(e["id"] for e in st["enemies"] if e.get("blocked")))
        order = hint["order"]
        self.assertIn((order["x"], order["y"]), [(p["x"], p["y"]) for p in points])

    def test_coverage_scores_beat_shorter_move_and_fail_closed(self):
        st = level10("h.pos={x=440,y=580};h.nav_rally.pos=h.pos")
        hero = st["heroes"][0]
        # Both points were verified by the same native validator. The nearer
        # road position covers one rally and the midpoint covers two.
        hero["move_candidates"] = [p for p in hero["move_candidates"] if p["x"] in (530, 507)]
        self.assertEqual(len(hero["move_candidates"]), 2)
        self.assertEqual(position_hint(st, {})["order"]["x"], 530)
        next(t for t in st["towers"] if t["holder_id"] == "14")["blocked"] = True
        self.assertEqual(position_hint(st, {})["order"]["x"], 507)
        hero.pop("move_candidates")
        self.assertIsNone(position_hint(st, {}))

    def test_only_paused_and_fully_validated_candidates(self):
        actual = native("kr1", _L10 + """
local checked,walks=0,0
local cell,walk=G.cell_is_only,G.find_waypoints
G.cell_is_only=function(self,...)
    checked=checked+1
    return cell(self,...)
end
G.find_waypoints=function(self,...)
    walks=walks+1
    return walk(self,...)
end
local function absent() assert(not state().heroes[1].move_candidates) end
store.paused=false
for i=1,15 do absent() end
store.paused=true
gui.pauseview.hidden=false;absent();gui.pauseview.hidden=true
gui.notiview.hidden=false;absent();gui.notiview.hidden=true
h.nav_rally.new=true;absent();h.nav_rally.new=false
local a,b=towers["12"],towers["13"]
store.entities[a.id],store.entities[b.id]=nil,nil
absent()
store.entities[a.id],store.entities[b.id]=a,b
e.health.dead=true;absent();e.health.dead=false
assert(checked==0 and walks==0,checked.."/"..walks)
for i=1,11 do store.tick_ts=store.tick_ts+1;store.paused=false;state() end
store.paused=true
local points=state().heroes[1].move_candidates
assert(#points>1 and #points<=16 and checked>0 and walks>0)
assert(not h.nav_rally.new and #h.nav_grid.waypoints==0)
local function refused(code)
    local result=send("move_hero",{x=530,y=536.5})
    assert(not result.ok and result.error.code==code)
    for _,p in ipairs(state().heroes[1].move_candidates or {}) do
        assert(p.x~=530 or p.y~=536.5)
    end
end
G.cell_is_only=function() return false end
absent()
refused("INVALID_TERRAIN")
G.cell_is_only=cell
G.find_waypoints=function() return nil end
refused("UNREACHABLE_TARGET")
G.find_waypoints=walk
local nearby=P.valid_node_nearby
P.valid_node_nearby=function() return false end
absent()
refused("INVALID_TERRAIN")
P.valid_node_nearby=nearby
-- An actual illegal L10 destination is rejected without stubbing the grid.
local bad=send("move_hero",{x=349,y=755})
assert(not bad.ok and bad.error.code=="INVALID_TERRAIN")
return _REAL_JSON.encode(points)
""")
        self.assertEqual(len(actual), len({(p["x"], p["y"]) for p in actual}))
        for p in actual:
            with self.subTest(p=p):
                receipt = native("kr1", _L10 + f"""
return _REAL_JSON.encode(call("move_hero",{{x={p['x']},y={p['y']}}}))
""")
                self.assertEqual(receipt["rally_pos"], {"x": p["x"], "y": p["y"]})

    def test_each_shortlist_path_has_a_private_cache(self):
        for gid, hero, foe in (("kr1", "elora", "brigand"), ("kr2", "alric", "desert_wolf_small"),
                               ("kr3", "elves_archer", "gnoll_reaver")):
            with self.subTest(gid=gid):
                walks = native(gid, ENEMY_ON_PATH + f"""
level_paths(2)
local h=spawn("hero_{hero}")
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
h.pos=P.paths[1][1][70]
h.nav_rally.pos=h.pos
enemy("enemy_{foe}",2)
local tower=spawn("tower_archer_1")
tower.pos=P.paths[1][1][75];tower.tower.holder_id="5"
call("get_state")
store.tick_ts=store.tick_ts+10
local cache,route,walks=G.waypoints_cache,G.find_waypoints,0
G.find_waypoints=function(self,start,rally,...)
    assert(self.waypoints_cache~=cache and next(self.waypoints_cache)==nil)
    assert(start~=h.pos and rally~=h.nav_rally.pos)
    walks=walks+1
    return route(self,start,rally,...)
end
local candidates=call("get_state").heroes[1].move_candidates
assert(G.waypoints_cache==cache and candidates and #candidates>0)
return _REAL_JSON.encode(walks)
""")
                self.assertGreater(walks, 1)

    def test_cross_game_shortlist_limit_and_move_receipts(self):
        for gid, hero, foe in (("kr1", "magnus", "brigand"), ("kr2", "wizard", "desert_wolf_small"),
                               ("kr3", "veznan", "gnoll_reaver")):
            with self.subTest(gid=gid):
                data = native(gid, ENEMY_ON_PATH + SPRITE_FRAMES + f"""
level_paths(2)
local h=spawn("hero_{hero}")
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
h.pos=P.paths[1][1][#P.paths[1][1]-2];h.nav_rally.pos=h.pos
local e=enemy("enemy_{foe}",2)
local tower=spawn("tower_archer_1")
tower.pos=P.paths[1][1][75];tower.tower.holder_id="5"
call("get_state")
store.tick_ts=store.tick_ts+10
local points=call("get_state").heroes[1].move_candidates
for _,p in ipairs(points) do
    local pos=call("move_hero",{{hero_id=h.id,x=p.x,y=p.y}}).rally_pos
    assert(pos.x==p.x and pos.y==p.y)
    h.nav_rally.new=false;h.nav_rally.pos=h.pos;h.nav_grid.waypoints={{}}
end
return _REAL_JSON.encode(#points)
""")
                self.assertGreater(data, 0)
                self.assertLessEqual(data, 16)

    def test_no_contact_can_prompt_with_rising_xp_and_short_idle(self):
        st = level10()
        h = st["heroes"][0]
        h.update(idle_sec=1, no_contact_sec=22)
        self.assertNotIn("xp_stalled_sec", h)
        digest = summarize_state(st)
        self.assertEqual(digest["position_hint"]["reason"], "idle_xp")
        self.assertEqual(digest["heroes"][0]["no_contact_sec"], 22)
        self.assertNotIn("hero_idle_hint", digest)
        self.assertIsNone(position_hint(st, {}, [{"cmd": "move_hero", "tick_ts": st["battle"]["tick_ts"]}]))
        for changes in ({"recent_support": True}, {"state": "engaged"}, {"state": "moving"},
                        {"hp": 1}, {"is_clone": True}, {"dead": True}, {"no_contact_sec": 7}):
            with self.subTest(changes=changes):
                current = summarize_state({**st, "heroes": [dict(h, **changes)]})
                self.assertNotIn("position_hint", current)
                self.assertNotIn("hero_idle_hint", current)
        h.pop("move_candidates")
        self.assertIn("no contact 22s", summarize_state(st)["hero_idle_hint"])

    def test_ellipse_edges_and_sparse_coverage(self):
        st = level10()
        h = st["heroes"][0]
        profile = h["combat_profile"]
        for dx, dy, inside in ((49, 0, False), (50, 0, True), (0, 35, True), (0, 105, True),
                               (0, 106, False), (150, 0, True), (151, 0, False)):
            self.assertEqual(in_basic_range(profile, {"x": 0, "y": 0}, {"x": dx, "y": dy}), inside)
        for change in ({"is_holder": True}, {"blocked": True}, {"constructing": True},
                       {"can_rally": False}, {"rally_pos": None}):
            towers = [dict(t, **change) for t in st["towers"]]
            self.assertNotIn("rallies_in_range", summarize_state({**st, "towers": towers})["heroes"][0])
        profile.pop("ranged_range")
        self.assertNotIn("rallies_in_range", summarize_state(st)["heroes"][0])

    def test_real_death_aura_bullet_and_payload_geometry(self):
        for gid, names in (
            ("kr1", ["demon", "demon_cerberus", "goblin_zapper", "abomination"]),
            ("kr2", ["abomination", "blazefang"]),
            ("kr3", ["boomshrooms", "perython_rock_thrower", "arachnomancer"]),
        ):
            for name in names:
                with self.subTest(enemy=name):
                    result = native(gid, ENEMY_ON_PATH + SPRITE_FRAMES + f'local name="enemy_{name}"\n' + _BLAST)
                    enemy = result["enemy"]
                    if name == "arachnomancer":
                        self.assertTrue(result["spawned"])
                        self.assertEqual(result["hits"], [])
                        self.assertNotIn("death_explosion", enemy)
                    else:
                        # Centre, 0.99R horizontally, 0.69R vertically. 0.71R misses.
                        self.assertEqual(result["hits"], [1, 2, 4])
                        self.assertEqual(enemy["death_explosion"]["radius"], result["radius"])
                        reach = max(result["radius"], enemy.get("ranged_range", 0))
                        self.assertEqual(_safe_distance(enemy), reach + 15)

    def test_blast_veto_for_target_bystander_and_melee(self):
        st = level10()
        h = st["heroes"][0]
        target = st["enemies"][0]
        p = position_hint(st, {})["order"]
        h["move_candidates"] = [{"x": p["x"], "y": p["y"]}]
        target["death_explosion"] = {"radius": 120}
        self.assertIsNone(position_hint(st, {}))
        target.pop("death_explosion")
        other = dict(target, id=123, pos={"x": p["x"], "y": p["y"] - 49})
        st["enemies"].append(other)
        self.assertIsNotNone(position_hint(st, {}))
        other["death_explosion"] = {"radius": 60}
        self.assertIsNone(position_hint(st, {}))
        self.assertEqual(_safe_distance(dict(other, ranged=True, ranged_range=180)), 195)
        st["enemies"].pop()
        h["combat_profile"].pop("ranged_range")
        target["pos"] = {"x": p["x"], "y": p["y"]}
        self.assertIsNotNone(position_hint(st, {}))
        target["death_explosion"] = {"radius": 60}
        self.assertIsNone(position_hint(st, {}))
