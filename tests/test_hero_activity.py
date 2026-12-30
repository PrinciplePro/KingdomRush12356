"""Offline hero scripts, animations and contact telemetry in the three native VMs."""

import unittest

from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.positioning import _travel_seconds
from tests.support.luajit import ENEMY_ON_PATH, SPRITE_FRAMES, native

_HERO = """
level_paths(2)
store.wave_group_number=1
store.damage_queue={}
local h=spawn(name)
if skill then h.hero.skills[skill].level=1 end
h.pos={x=430,y=300}
h.nav_rally.pos=h.pos
h.nav_rally.center=h.pos
for i=1,level do
    h.hero.level=i
    h.hero.fn_level_up(h,store)
end
h.hero.xp=require("game_settings").hero_xp_thresholds[level-1] or 0
h.health.hp=h.health.hp_max
if h.main_script.insert then h.main_script.insert(h,store) end
local function add_enemy(distance)
    local e=enemy(({kr1="enemy_brigand",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME],70)
    h.pos={x=e.pos.x-distance,y=e.pos.y}
    h.nav_rally.pos=h.pos
    h.nav_rally.center=h.pos
    return e
end
local co=coroutine.create(h.main_script.update)
local function step()
    assert(coroutine.resume(co,h,store))
    frames(h)
    tick()
end
local function row() return call("get_state").heroes[1] end
"""


def scene(gid, name, script, *, level=1, skill=None):
    options = f'local name,level,skill="{name}",{level},{repr(skill) if skill else "nil"}\n'
    return native(gid, ENEMY_ON_PATH + SPRITE_FRAMES + options + _HERO + script)


class TestHeroActivity(unittest.TestCase):
    def test_real_stationary_shots_and_melee_approach(self):
        for gid, ranged, melee in (
            ("kr1", ["magnus", "alleria", "bolin", "elora", "denas"], ["gerald"]),
            ("kr2", ["priest", "wizard"], ["alric"]),
            ("kr3", ["arivan", "elves_archer", "veznan"], ["lynn", "xin", "bravebark"]),
        ):
            for hero in ranged + melee:
                with self.subTest(hero=hero):
                    distance = 100 if hero in ranged else 25
                    seen = scene(gid, "hero_" + hero, f"local e=add_enemy({distance})\n" + """
local seen={}
for i=1,180 do
    step()
    local anim=h.render.sprites[1].name
    if not seen[anim] then
        local r=row()
        if anim:find("^shoot") or anim:find("^attack") or anim=="reload" then
            assert(h.motion.speed.x==0 and h.motion.speed.y==0 and #h.nav_grid.waypoints==0)
            assert(r.state=="engaged" and not r.no_contact_sec,anim.." "..r.state)
        elseif anim:find("^walk") or anim:find("^run") then
            assert(r.state=="moving",anim.." "..r.state)
        end
        seen[anim]=r.state
    end
end
return _REAL_JSON.encode(seen)
""")
                    self.assertTrue(any(a.startswith(("shoot", "attack")) for a in seen), seen)
                    if hero == "bolin":
                        self.assertTrue({"shootAimRightLeft", "shootRightLeft", "reload"} <= seen.keys())
                    if hero in melee:
                        self.assertIn("moving", seen.values())

    def test_mirage_does_not_erase_contact_gap_or_generate_xp_stall(self):
        st = scene("kr1", "hero_magnus", """
-- No enemies means no measurement, even though the native script casts and earns XP.
for i=1,420 do step() end
assert(h.hero.xp>4000 and not row().no_contact_sec)
local e=add_enemy(400)
local xp=h.hero.xp
store.paused=false
call("configure_auto_pause",{enabled=false})
local found
for i=1,960 do
    step()
    bridge:update(store.tick_length)
    assert(not bridge.last_error,bridge.last_error)
    if i%15==0 then
        local r=row()
        assert(not r.xp_stalled_sec)
        if r.state=="idle" and (r.idle_sec or 0)<4 and (r.no_contact_sec or 0)>=20 then found=true end
    end
end
assert(found and h.hero.xp>=xp+200)
store.paused=true
local st=call("get_state")
assert(row().no_contact_sec==st.heroes[1].no_contact_sec)
h.regen.last_hit_ts=store.tick_ts
assert(not row().no_contact_sec)
return _REAL_JSON.encode(st)
""", level=5)
        h = st["heroes"][0]
        self.assertGreaterEqual(h["no_contact_sec"], 31)
        self.assertNotIn("xp_stalled_sec", h)
        self.assertIn("no_contact_sec", summarize_state(st)["heroes"][0])
        recorder = BlackboxRecorder()
        recorder.record_state(st)
        recorder.record_execute({}, "max_run_seconds", st)
        recorder.record_state(st)
        self.assertEqual(recorder.decisions[0]["heroes"][0]["no_contact_sec"], h["no_contact_sec"])
        facts = [d for d in recorder.analyze()["diagnostics"] if d["kind"].startswith("HERO_")]
        self.assertEqual([(d["kind"], d["basis"], d["duration_sec"]) for d in facts],
                         [("HERO_NO_CONTACT", "observed", h["no_contact_sec"])])

    def test_no_contact_boundaries_and_independent_xp_gap(self):
        self.assertTrue(scene("kr3", "hero_arivan", """
local e=add_enemy(400)
local function wait_for_gap()
    for i=1,10 do store.tick_ts=store.tick_ts+1; row() end
    assert(row().no_contact_sec>=8)
end
wait_for_gap()
store.tick_ts=store.tick_ts+5
assert(not row().no_contact_sec and row().xp_stalled_sec>=12)
wait_for_gap()
h.soldier.target_id=e.id
assert(not row().no_contact_sec)
h.soldier.target_id=nil
wait_for_gap()
e.health.dead=true
assert(not row().no_contact_sec)
e.health.dead=false
wait_for_gap()
gui.manual_gui_hide=true
assert(not row().no_contact_sec)
gui.manual_gui_hide=false
wait_for_gap()
h.health.dead=true
assert(not row().no_contact_sec)
h.health.dead=false
wait_for_gap()
store.tick_ts=1
assert(not row().no_contact_sec)
return _REAL_JSON.encode(true)
"""))

    def test_real_motion_wins_over_attack_pose(self):
        for gid, name in (("kr1", "hero_magnus"), ("kr2", "hero_priest"), ("kr3", "hero_arivan")):
            with self.subTest(hero=name):
                self.assertTrue(scene(gid, name, """
local e=add_enemy(100)
h.motion.arrived=false
h.render.sprites[1].name="shoot"
assert(row().state=="engaged")
h.soldier.target_id=e.id
h.nav_rally.new=true
assert(row().state=="moving")
h.nav_rally.new=false
h.nav_grid.waypoints={e.pos}
assert(row().state=="moving")
h.nav_grid.waypoints={}
h.motion.speed.y=0.5
assert(row().state=="moving")
h.motion.speed.y=0
assert(row().state=="engaged")
return _REAL_JSON.encode(true)
"""))

    def test_native_targeted_skills_support_and_self_casts(self):
        # Skill animations and behaviours come from the native update coroutine.
        cases = [
            ("kr1", "elora", None, 100, "chill", "attack"),
            ("kr1", "denas", None, 400, "buffTowers", "support"),
            ("kr2", "priest", None, 400, "holylight", "support"),
            ("kr2", "alric", "sandwarriors", 90, "sandwarrior", "attack"),
            ("kr2", "alric", "sandwarriors", 400, "sandwarrior", "absent"),
            ("kr3", "lynn", "weakening", 28, "weakeningCurse", "attack"),
            ("kr3", "arivan", "stone_dance", 400, "stoneCast", "self"),
            ("kr3", "xin", "mind_over_body", 400, "drink", "support"),
        ]
        for gid, hero, skill, distance, anim, kind in cases:
            with self.subTest(hero=hero, distance=distance):
                st = scene(gid, "hero_" + hero, f'local e=add_enemy({distance}); local anim="{anim}"\n' + """
local t=spawn("tower_archer_1")
t.pos={x=h.pos.x+30,y=h.pos.y};t.tower.holder_id="1"
local s=spawn(E.entities.tower_barrack_1.barrack.soldier_type)
s.health.hp=s.health.hp_max*0.4
s.pos={x=h.pos.x+45,y=h.pos.y}
e.health.armor=0.7;e.health.hp=1000;e.health.hp_max=1000
local cast
for i=1,940 do
    if name=="hero_xin" and i==590 then h.health.hp=h.health.hp_max*0.4 end
    step()
    if i%6==0 then
        local r=row()
        if h.render.sprites[1].name==anim then cast=r end
    end
end
return _REAL_JSON.encode({cast=cast,last=row()})
""", level=5 if gid == "kr1" else 1, skill=skill)
                if kind == "absent":
                    self.assertNotIn("cast", st)
                    self.assertIn("no_contact_sec", st["last"])
                    continue
                cast = st["cast"]
                self.assertEqual(cast["state"], "engaged")
                if kind == "attack":
                    self.assertNotIn("no_contact_sec", cast)
                    self.assertNotIn("recent_support", cast)
                elif kind == "support":
                    self.assertTrue(cast["recent_support"])
                    self.assertIn("no_contact_sec", cast)
                else:
                    self.assertIn("no_contact_sec", st["last"])

    def test_unlocked_projectiles_are_not_basic_rally_coverage(self):
        for gid, hero, skill in (("kr1", "thor", None), ("kr1", "hacksaw", None),
                                 ("kr2", "giant", "boulderthrow"), ("kr2", "alien", "energyglaive"),
                                 ("kr3", "durax", "shardseed"), ("kr3", "elves_denas", "shield_strike")):
            with self.subTest(hero=hero):
                st = scene(gid, "hero_" + hero, """
assert(E.entities[name].ranged.attacks[1].disabled and not h.ranged.attacks[1].disabled)
local t=spawn("tower_barrack_1")
t.tower.holder_id="8";t.pos=h.pos;t.barrack.rally_pos={x=h.pos.x+100,y=h.pos.y}
return _REAL_JSON.encode(call("get_state"))
""", level=6 if gid == "kr1" else 1, skill=skill)
                self.assertNotIn("ranged_range", st["heroes"][0]["combat_profile"])
                self.assertNotIn("rallies_in_range", summarize_state(st)["heroes"][0])
        # A slow basic projectile is still a basic attack.
        pirate = scene("kr2", "hero_pirate", 'return _REAL_JSON.encode(row().combat_profile)')
        self.assertEqual(pirate["ranged_range"], 140)

    def test_teleport_thresholds_and_animation_timing(self):
        for gid, hero, minimum, delay in (
            ("kr1", "magnus", 100, 0), ("kr1", "10yr", 100, 0),
            ("kr2", "wizard", 100, 0), ("kr2", "priest", None, None),
            ("kr3", "bravebark", 140, 0.7), ("kr3", "veznan", 100, 0),
        ):
            with self.subTest(hero=hero):
                data = scene(gid, "hero_" + hero, """
for i=1,60 do step() end
local start=store.tick_ts
local old=h.pos.x
local d=h.teleport.min_distance
local su=require("script_utils")
local st=call("get_state")
-- Teleport uses world distance even vertically, unlike attack range.
local u=require("utils")
local above={x=old,y=h.pos.y+d*0.8}
assert(not u.is_inside_ellipse(above,h.pos,d) and not su.hero_will_teleport(h,above))
h.nav_rally.new=true
h.nav_rally.pos={x=old+d,y=h.pos.y}
h.nav_rally.center=h.nav_rally.pos
assert(not su.hero_will_teleport(h,h.nav_rally.pos))
h.nav_rally.pos.x=old+d+1
local will_teleport=su.hero_will_teleport(h,h.nav_rally.pos) and true or false
assert(will_teleport==(not h.teleport.disabled))
local seen={}
for i=1,180 do
    step()
    local anim=h.render.sprites[1].name
    if h.pos.x==old+d+1 and anim=="idle" then break end
    if not seen[anim] then seen[anim]=row().state end
end
return _REAL_JSON.encode({st=st,seen=seen,elapsed=store.tick_ts-start})
""")
                profile = build_loadout_report(data["st"])["heroes"][0]["combat_profile"]
                if minimum is None:
                    self.assertNotIn("can_teleport", profile)
                    self.assertFalse(any(k.startswith("teleport_") for k in profile))
                    self.assertIn("moving", data["seen"].values())
                    continue
                self.assertEqual(profile["teleport_min_distance"], minimum)
                self.assertEqual(profile["teleport_delay"], delay)
                self.assertEqual(data["seen"]["teleport_out"], "moving")
                self.assertEqual(data["seen"]["teleport_in"], "moving")
                self.assertAlmostEqual(_travel_seconds(profile, minimum), minimum / profile["move_speed"])
                self.assertAlmostEqual(_travel_seconds(profile, minimum + 1), data["elapsed"], delta=0.08)
                self.assertEqual(_travel_seconds(profile, 600), _travel_seconds(profile, minimum + 1))
                self.assertIsNone(_travel_seconds(dict(profile, can_teleport=False), 600))
                self.assertIsNone(_travel_seconds(dict(profile, teleport_anim_sec=None), 600))
