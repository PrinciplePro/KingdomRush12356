"""Tower coverage, flight deadlines and rescue evidence against the three desktop VMs."""

import unittest

from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import _leak_summary
from tactics.topology import analyze_tower_topology
from tests.support.luajit import ENEMY_ON_PATH, GAMES, native


class AirDefense(unittest.TestCase):
    def test_actual_roads_and_portal_tail(self):
        for gid, stage in zip(GAMES, (7, 12, 13)):
            with self.subTest(gid=gid):
                paths = native(gid, f"level_paths({stage})" + """
local paths=call("get_state").paths
for i,p in ipairs(paths) do
    local last=P:get_end_node(i)
    assert(p.node_count==last and p.waypoints[#p.waypoints].ni==last)
    assert(p.exit_pos.x==P.paths[i][1][last].x)
    assert(p.next_path_index==P.path_connections[i])
    if p.next_path_index then assert(p.remaining_after_path_px>0) end
end
return _REAL_JSON.encode(paths)
""")
                source = next(p for p in paths if p.get("next_path_index"))
                end = source["exit_pos"]
                topo = analyze_tower_topology([dict(id=5, pos=end, attack_range=1, can_hit_air=True)], paths)
                lane = topo["air_coverage"][str(source["path_index"])]
                self.assertIn("T5", lane["towers"])
                self.assertGreater(lane["exit_gap_px"], 0)

    def test_l09_window_precedes_exit_warning_and_excludes_ground_and_manual(self):
        state = native("kr1", """
level_paths(9)
local pi,spi=3,2
local last=P:get_end_node(pi)
local nodes=P.paths[pi][spi]
assert(last<#nodes)
local bird=spawn("enemy_gargoyle")
bird.nav_path.pi,bird.nav_path.spi,bird.nav_path.ni=pi,spi,last-80
bird.pos=nodes[last-80]
local function tower(name,slot,n)
    local t=spawn(name)
    t.pos=nodes[last-n]
    t.tower.holder_id=slot
    return t
end
local archer=tower("tower_archer_1",1,80)
tower("tower_engineer_3",2,12)
tower("tower_sunray",3,10)
tower("tower_barrack_1",4,9)
local mage=tower("tower_mage_1",5,8)
mage.tower.blocked=true
local state=call("get_state")
local e=state.enemies[1]
assert(e.eta_sec>5 and e.aa_window_sec>0 and e.aa_window_sec<5)
local U=require("utils")
local center={x=archer.pos.x+archer.tower.range_offset.x,y=archer.pos.y+archer.tower.range_offset.y}
local i=last
while not U.is_inside_ellipse(nodes[i],center,archer.attacks.range) do i=i-1 end
local dist=0
for j=bird.nav_path.ni,i-1 do
    dist=dist+math.sqrt((nodes[j].x-nodes[j+1].x)^2+(nodes[j].y-nodes[j+1].y)^2)
end
assert(math.abs(e.aa_window_sec-dist/bird.motion.max_speed)<0.006)
call("configure_auto_pause",{enabled=true,new_enemy_type=false})
call("set_paused",{paused=false})
tick()
bridge:update(1/30)
assert(call("get_state").last_auto_pause.reason=="tower_blocked")
-- The higher priority event must not consume the air warning.
call("set_paused",{paused=false})
tick()
bridge:update(1/30)
local hit=call("get_state").last_auto_pause
assert(hit.reason=="leak_danger" and hit.detail.tier=="warning")
assert(hit.detail.aa_window_sec==e.aa_window_sec and hit.detail.eta_sec==e.eta_sec)
mage.tower.blocked=false
assert(call("get_state").enemies[1].aa_window_sec>e.aa_window_sec)
mage.tower.blocked=true
bird.nav_path.ni=last-12
assert(call("get_state").enemies[1].aa_window_sec==0)
archer.tower.blocked=true
assert(call("get_state").enemies[1].aa_window_sec==nil)
return _REAL_JSON.encode(state)
""")
        hot = summarize_state(state)
        self.assertEqual(hot["top_threats"][0]["aa_window_sec"], state["enemies"][0]["aa_window_sec"])
        air = hot["lane_pressure"]["3"]["air_coverage"]
        self.assertEqual(air["towers"], ["T1"])
        self.assertGreater(air["exit_gap_px"], 300)
        self.assertEqual([t["can_hit_air"] for t in hot["towers"]], [True, False, False, False, True])
        self.assertTrue(hot["towers"][2]["special_actions"][0]["can_hit_air"])  # Sunray needs a manual shot

    def test_l10_fast_wolf_and_terrain_checked_rain(self):
        data = native("kr1", ENEMY_ON_PATH + """
level_paths(10)
store.visible_coords={top=REF_H}
local last=P:get_end_node(1)
local w=enemy("enemy_wolf_small", last-48)
gui.power_1={mode="ready",fire=function() end}
store.level.fn_can_power=function() error("read probe called the level callback") end
local function advance()
    call("set_paused",{paused=false})
    tick()
    bridge:update(1/30)
    return call("get_state")
end
call("configure_auto_pause",{enabled=true,new_enemy_type=false,leak_danger_nodes=12})
local warning=advance()
local shot=warning.enemies[1].rain_target
assert(shot.lead_pos.y>w.pos.y)
assert(math.abs((REF_H-shot.lead_pos.y)/E.entities.power_fireball.bullet.max_speed-shot.first_impact_sec)<0.006)
call("cast_ability",{slot=1,x=shot.lead_pos.x,y=shot.lead_pos.y})
w.nav_path.ni=last-20
w.pos=P.paths[1][1][w.nav_path.ni]
local critical=advance()
assert(critical.last_auto_pause.detail.tier=="critical")
assert(critical.enemies[1].rain_target.first_impact_sec<shot.first_impact_sec)
w.nav_path.ni=last-1
w.pos=P.paths[1][1][w.nav_path.ni]
assert(call("get_state").enemies[1].rain_target.reason=="no_verified_point")
return _REAL_JSON.encode(warning)
""")
        hot = summarize_state(data)
        self.assertEqual(hot["last_auto_pause"]["detail"]["tier"], "warning")
        wolf = hot["top_threats"][0]
        self.assertGreater(wolf["eta_sec"], 4)
        self.assertEqual(wolf["dodge"]["scope"], "melee_only")
        rain = hot["strike_targets"][0]["rain_target"]
        self.assertEqual(rain["enemy_id"], wolf["id"])
        self.assertLess(rain["first_impact_sec"], 0.6)

    def test_native_first_rain_hit_tracks_actual_top_and_damages_air(self):
        for gid in ("kr1", "kr2"):
            with self.subTest(gid=gid):
                native(gid, ENEMY_ON_PATH + """
level_paths(2)
gui.power_1={mode="ready"}
simulation.queue_remove_entity=function() end
local bird=enemy(KR_GAME=="kr1" and "enemy_gargoyle" or "enemy_wasp_queen",80)
for _,top in ipairs({700,850}) do
    store.visible_coords={top=top}
    store.damage_queue={}
    local fall=call("get_state").abilities[1].fall
    local ctrl=E:create_entity("power_fireball_control")
    ctrl.pos.x,ctrl.pos.y=380,398
    local shot
    simulation.queue_insert_entity=function(_,e)
        if not shot and e.template_name=="power_fireball" then shot=e end
    end
    local ok,err=coroutine.resume(coroutine.create(ctrl.main_script.update),ctrl,store)
    assert(ok,err)
    assert(shot.bullet.from.y==top and fall.top==top)
    local target=shot.bullet.to
    bird.pos={x=target.x,y=target.y}
    local predicted=(fall.top-target.y)/fall.speed
    local start=store.tick
    local fn=coroutine.create(shot.main_script.update)
    while coroutine.status(fn)~="dead" and store.tick-start<100 do
        local done,msg=coroutine.resume(fn,shot,store)
        assert(done,msg)
        if #store.damage_queue>0 then break end
        tick()
    end
    assert(store.damage_queue[1].target_id==bird.id)
    assert(math.abs(predicted-(store.tick-start)*store.tick_length)<2*store.tick_length)
end
return "true"
""")

    def test_runtime_reinforcement_aliases_and_blackbox(self):
        for gid in GAMES:
            for cap in (0, 1, 2, 4, 5):
                with self.subTest(gid=gid, cap=cap):
                    data = native(gid, ENEMY_ON_PATH + f"local cap={cap}\n" + """
level_paths(2)
local u=require("upgrades")
local levels={}
for _,k in ipairs(u.display_order) do levels[k]=5 end
u:set_levels(levels)
u:patch_templates(cap)
store.level.max_upgrade_level=cap
gui.power_1={mode="cooldown"}
gui.power_2={mode="ready"}
local e=enemy(({kr1="enemy_gargoyle",kr2="enemy_wasp",kr3="enemy_perython"})[KR_GAME],30)
local st=call("get_state")
require("hump.signal").emit("enemy-reached-goal",e)
return _REAL_JSON.encode({state=st,events=call("get_events").events})
""")
                    ranged = cap >= (2 if gid == "kr3" else 5)
                    hot = summarize_state(data["state"])
                    self.assertTrue(hot["abilities"][0]["can_hit_air"])
                    self.assertEqual(hot["abilities"][1]["can_hit_air"], ranged)
                    rec = BlackboxRecorder()
                    rec.record_state(data["state"])
                    rec.record_events(data["events"])
                    result = rec.analyze()
                    leak = result["leak_events"][0]
                    self.assertTrue(leak["flying"])
                    self.assertEqual(leak["ready_abilities"], ["power_2"])
                    self.assertEqual(leak["ready_air_abilities"], ["power_2"] if ranged else [])
                    self.assertEqual("UNUSED_ABILITIES_AT_LEAK" in result["root_causes"], ranged)
                    self.assertEqual(result["resource_waste"]["leaks_with_unused_abilities"], int(ranged))
                    self.assertEqual(_leak_summary([leak])[0]["unused_abilities_seen"], leak["ready_air_abilities"])

    def test_legacy_unverified_reinforcements_and_ground_leaks(self):
        rec = BlackboxRecorder()
        rec.record_events([dict(type="enemy_leaked", seq=i+1, data=dict(flying=f, ready_abilities=["power_2"]))
                           for i, f in enumerate([True, False])])
        result = rec.analyze()
        self.assertEqual(result["resource_waste"]["leaks_with_unused_abilities"], 1)
        self.assertEqual(result["leak_events"][0]["ready_air_abilities"], [])

    def test_urgent_wolf_keeps_a_strike_slot_next_to_heavy_clusters(self):
        enemies = [dict(id=i, hp=2500, pos=dict(x=150*i, y=200), eta_sec=10+i) for i in range(5)]
        enemies.append(dict(id=99, hp=42, pos=dict(x=850, y=200), eta_sec=1.2))
        strikes = summarize_state(dict(in_battle=True, enemies=enemies))["strike_targets"]
        self.assertEqual(len(strikes), 4)
        self.assertIn([99], [s["enemy_ids"] for s in strikes])

    def test_fast_unblocked_enemy_precedes_a_held_pack(self):
        pack = [dict(id=i, blocked=True, nodes_to_goal=i, effective_speed=0) for i in range(1, 10)]
        wolf = dict(id=10, nodes_to_goal=46, effective_speed=96, eta_sec=3.5,
                    dodge=dict(scope="melee_only", chance=0.3))
        bird = dict(id=11, nodes_to_goal=30, effective_speed=46, eta_sec=4.8, flying=True)
        state = dict(in_battle=True, battle=dict(tick=5), enemies=pack + [bird, wolf],
                     last_auto_pause=dict(reason="leak_danger", tick=5, detail=dict(enemy_id=9)))
        summary = summarize_state(state)
        self.assertEqual([e["id"] for e in summary["top_threats"][:2]], [10, 11])
        self.assertEqual(summary["top_threats"][0]["dodge"]["scope"], "melee_only")
        rec = BlackboxRecorder()
        rec.record_execute({}, "leak_danger", state)
        self.assertEqual([e["id"] for e in rec.decisions[0]["threats"]], [10, 11, 9])
        self.assertEqual(state["enemies"][0]["id"], 1)
