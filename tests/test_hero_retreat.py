"""P3a through the real client, paused Lua handlers and three installed game VMs."""

import asyncio
import json
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from mcp_bridge.server import create_server
from mcp_bridge.session import DEFAULT_PAUSE_ON_EVENTS
from tactics.bridge_client import BridgeCommandError
from tactics.executor import MAX_ACTIONS, MAX_RESUMES
from tests.support.luajit import ENEMY_ON_PATH, GAMES
from tests.support.orders import BLOCK, BLOCK_SETUP, BUILD, UNBLOCK, UPGRADE, battle, queue

HERO = """
level_paths(2)
local h=spawn(({kr1="hero_magnus",kr2="hero_wizard",kr3="hero_veznan"})[KR_GAME])
h.hero.fn_level_up(h,store)
h.health.hp,h.health.hp_max=100,100
h.pos=P.paths[1][1][40]
h.nav_rally.pos=h.pos
c.pos=P.paths[1][1][70]
c.tower.default_rally_pos=c.pos
assert(h.id==4)
"""
NEAR = dict(near_tower="T03", offset="back", path_index=1)
POINT = dict(x=742, y=514)
RETREAT = dict(type="hero_retreat", hero_id=4, hp_lte=0.4, to=POINT, max_actions=1)
LOW = "advance=function() h.health.hp=40 end\n"


def run_orders(w, *others, order=RETREAT, **kw):
    kw.setdefault("max_seconds", 3)
    return w.session.execute(standing_orders=[*others, order], **kw)[0]


def during_settlement(change, tick=1):
    return f"""
local step=simulation.do_tick
local pulses=0
simulation.do_tick=function()
    step()
    if store.paused then
        pulses=pulses+1
        if pulses=={tick} then {change} end
    end
end
"""


class RetreatTests(unittest.TestCase):
    def test_four_tools_and_strict_mcp_binding(self):
        with battle(HERO + LOW) as w:
            server, _ = create_server(session=w.session)
            self.assertEqual(sorted(t.name for t in asyncio.run(server.list_tools())),
                             ["act", "execute", "inspect", "observe"])
            for bad in [dict(RETREAT, hero_id="4"), dict(RETREAT, max_actions=True),
                        dict(RETREAT, to=dict(POINT, near_tower="03")), dict(RETREAT, hp_lte="0.4"),
                        *[dict(type="cast_ability", ability_id=p) for p in ("power_1", "power_2", "power_3")]]:
                with self.subTest(bad=bad), self.assertRaisesRegex(ToolError, "standing_orders"):
                    asyncio.run(server.call_tool("execute", {"standing_orders": [bad]}))
            for threshold in (0, .4):
                reply = asyncio.run(server.call_tool("execute", {"standing_orders": [RETREAT], "hero_low_hp": threshold}))
                self.assertTrue(reply.is_error)
                self.assertIn("INVALID_PARAMS", reply.content[0].text)
            self.assertFalse(w.calls)
            reply = asyncio.run(server.call_tool("execute", {
                "standing_orders": [queue(BUILD), RETREAT, UNBLOCK], "max_seconds": 1,
            }))
            self.assertFalse(reply.is_error, reply.content)
            report = json.loads(reply.content[0].text)["standing_orders"]
            self.assertEqual([row["cmd"] for row in report["executed"]], ["move_hero", "build_tower"])
            self.assertFalse(w.sent("cast_ability"))

    def test_only_named_hero_and_never_a_clone(self):
        setup = HERO + """
local other=spawn("hero_durax")
other.hero.fn_level_up(other,store)
other.health.hp,other.health.hp_max=100,100
other.pos,other.nav_rally.pos=h.pos,h.pos
advance=function()
    other.health.hp=10
    if store.tick==314 then h.health.hp=40 end
end
"""
        with battle(setup, "kr3") as w:
            row, = run_orders(w, order=dict(RETREAT, to=NEAR))["standing_orders"]["executed"]
            self.assertEqual((row["hero_id"], row["tick"]), (4, 314))
        for change, why in [('h.clone={}', "INVALID_TARGET"), ('h.template_name="hero_durax_clone"', "INVALID_TARGET"),
                            ('h.render.sprites[1].name="respawn"', "HERO_DEAD"),
                            ('h.health.dead=true;h.health.death_ts=store.tick_ts', "HERO_DEAD"),
                            ('h.health.hp=0', "HERO_DEAD"), ('store.entities[h.id]=nil', "INVALID_TARGET")]:
            with self.subTest(change=change), battle(HERO + change, "kr3") as w:
                self.assertEqual(run_orders(w, order=dict(RETREAT, to=NEAR))["standing_orders"]["handoff"], why)
                self.assertFalse(w.sent("configure_auto_pause") or w.guards or w.sent("move_hero"))

    def test_recovery_or_repeated_low_never_orders_a_second_move(self):
        with battle(HERO + """
advance=function()
    if store.tick==301 or store.tick==330 then h.health.hp=30 end
    if store.tick==315 then h.health.hp=70 end
end
""") as w:
            result = run_orders(w, max_seconds=2)
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertEqual(result["standing_orders"]["resumes"], 1)
            self.assertEqual(len(w.sent("move_hero")), 1)
            self.assertEqual(w.session.execute(max_seconds=1)[0]["stop_reason"], "max_run_seconds")
            self.assertEqual(w.session.execute(max_seconds=1, hero_low_hp=.4)[0]["stop_reason"], "hero_low_hp")
            self.assertEqual(len(w.sent("move_hero")), 1)
            self.assertEqual(w.session._recorder.execute_configs[0]["standing_orders"], [RETREAT])

    def test_unused_authority_expires_and_manual_gold_is_not_owned(self):
        with battle(HERO + "advance=function() if store.tick==305 then h.health.hp=35 end end") as w:
            report = run_orders(w, gold_trigger=10)["standing_orders"]
            self.assertEqual((report["handoff"], report["remaining_actions"]), ("gold_threshold", {"hero_retreat": 1}))
            self.assertEqual(w.session.execute(max_seconds=1)[0]["stop_reason"], "max_run_seconds")
            self.assertFalse(w.actions)
        with battle(HERO + LOW) as w:
            report = run_orders(w, gold_trigger=300)["standing_orders"]
            self.assertEqual(report["handoff"], "conflicting_pause")
            self.assertEqual(report["other_pause_reasons"], ["gold_threshold"])
            self.assertFalse(w.actions)

    def test_unavailable_bridge_and_injected_guard_cannot_write(self):
        with battle(HERO) as w:
            with self.assertRaises(BridgeCommandError):
                w.session.act([dict(cmd="move_hero", hero_id=4, pause_guard={"retreat": RETREAT}, **POINT)])
            self.assertFalse(w.calls)
            w.inject = lambda c, p, r: r["data"].pop("guarded_retreat", None)
            with self.assertRaises(BridgeCommandError) as caught:
                run_orders(w)
            self.assertEqual(caught.exception.code, "GUARD_UNAVAILABLE")
            self.assertFalse(w.guards or w.sent("configure_auto_pause"))

    def test_native_heroes_only_retreat_once_and_recover(self):
        for gid in GAMES:
            with self.subTest(gid=gid), battle(HERO + """
advance=function()
    if store.tick==302 then h.health.hp=40 end
    if store.tick==320 then h.health.hp=85 end
end
""", gid) as w:
                result = run_orders(w, order=dict(RETREAT, to=NEAR))
                report = result["standing_orders"]
                self.assertEqual((result["stop_reason"], report["resumes"]), ("hero_ready", 1))
                self.assertEqual([a["cmd"] for a in w.actions], ["move_hero", "set_paused"])
                self.assertEqual([a["source"] for a in w.actions], ["standing_order"] * 2)
                self.assertEqual(report["remaining_actions"], {"hero_retreat": 0})
                row, = report["executed"]
                self.assertEqual((row["hero_id"], row["status"], row["tick"]), (4, "move_accepted", 302))
                self.assertEqual(row["rally_pos"], w.session._client.get_state()["heroes"][0]["rally_pos"])
                self.assertEqual(w.actions[0]["trigger_reason"], "hero_low_hp")
                self.assertEqual(w.actions[0]["rally_pos"], row["rally_pos"])
                self.assertEqual(len(w.sent("move_hero")), 1)
                self.assertFalse(w.sent("cast_ability"))
                self.assertEqual(w.session._client.get_state()["auto_pause_config"]["hero_low_hp"], 0)

    def test_initial_low_is_a_handoff(self):
        with battle(HERO + "h.health.hp=40") as w:
            result = run_orders(w)
            self.assertEqual(result["standing_orders"]["handoff"], "hero_low_hp")
            self.assertFalse(w.guards or w.sent("configure_auto_pause"))

    def test_long_window_with_no_ready_edge_or_second_move(self):
        # This declared threshold is above the native hero_ready arming band.
        setup = HERO + """
advance=function()
    if store.tick==500 or store.tick==1700 then h.health.hp=55 end
    if store.tick==900 then h.health.hp=100 end
end
"""
        with battle(setup) as w:
            result = run_orders(w, order=dict(RETREAT, hp_lte=.55, to={"x": 742.123, "y": 514.678}), max_seconds=60)
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertIn(result["battle"]["tick"], [2100, 2101])
            self.assertEqual([a["cmd"] for a in w.actions], ["move_hero", "set_paused"])
            self.assertEqual(w.actions[0]["receipt"]["rally_pos"], {"x": 742.123, "y": 514.678})
            self.assertEqual(w.actions[0]["rally_pos"], {"x": 742.12, "y": 514.68})

    def test_strict_authorization_no_io(self):
        with battle(HERO) as w:
            for bad in [dict(RETREAT, **{k: v}) for k, v in (
                ("hero_id", True), ("hero_id", "4"), ("hero_id", 0), ("hp_lte", 0), ("hp_lte", 1),
                ("hp_lte", True), ("hp_lte", float("nan")), ("max_actions", 2), ("max_actions", True),
                ("ability_id", "power_1"), ("to", {"near_tower": "T03"}), ("to", {"x": 1}),
                ("to", dict(NEAR, x=4, y=2)), ("to", dict(NEAR, offset="center")),
                ("to", dict(POINT, y=float("inf"))), ("to", dict(POINT, x=False)),
            )] + [{k: v for k, v in RETREAT.items() if k != missing} for missing in RETREAT]:
                with self.subTest(bad=bad), self.assertRaises(BridgeCommandError) as error:
                    run_orders(w, order=bad)
                self.assertEqual(error.exception.code, "INVALID_PARAMS")
            for args in (dict(hero_low_hp=0), dict(hero_low_hp=.4), dict(pause_on=[])):
                with self.assertRaises(BridgeCommandError):
                    run_orders(w, **args)
            with self.assertRaises(BridgeCommandError):
                run_orders(w, RETREAT)
            self.assertFalse(w.calls)


class DestinationTests(unittest.TestCase):
    def test_same_cell_retreat_probes_and_guarded_move_ignore_the_native_cache(self):
        # L02 node 70 and another legal point in its grid cell on each map.
        setup = HERO + LOW + """
h.teleport.disabled=true
local a=c.tower.default_rally_pos
local b={x=a.x+2,y=a.y}
local x,y=G:get_coords(a.x,a.y)
if G:get_coords(b.x,b.y)~=x then b.x=a.x-2 end
local bx,by=G:get_coords(b.x,b.y)
assert(bx==x and by==y)
local cache=G.waypoints_cache
G:find_waypoints(h.pos,h.nav_rally.pos,b,h.nav_grid.valid_terrains)
local path=cache.path
assert(path[#path].x==b.x and path[#path].y==b.y)
after=function(cmd)
    assert(G.waypoints_cache==cache and cache.path==path and path[#path].x==b.x)
    if cmd=="move_hero" then
        local wp=h.nav_grid.waypoints
        assert(wp~=path and wp[#wp].x==a.x and wp[#wp].y==a.y)
    end
end
"""
        order = dict(RETREAT, to=dict(near_tower="T03", offset="center"))
        for gid in GAMES:
            with self.subTest(gid=gid), battle(setup, gid) as w:
                report = run_orders(w, order=order)["standing_orders"]
                self.assertEqual([row["status"] for row in report["executed"]], ["move_accepted"])
                self.assertEqual(len(w.sent("move_hero")), 1)

    def test_zero_action_handoff_does_not_redirect_a_manual_move(self):
        # The KR1 L12 pair from live preflight_2. A rally receipt alone missed
        # the wrong final waypoint installed by a subsequent manual command.
        setup = """
level_paths(12)
local h=spawn("hero_elora")
h.hero.fn_level_up(h,store)
h.health.hp,h.health.hp_max=200,270
h.pos={x=525,y=136}
h.nav_rally.pos=h.pos
after=function(cmd)
    if cmd=="move_hero" then
        local wp=h.nav_grid.waypoints
        assert(wp[#wp].x==748 and wp[#wp].y==299)
    end
end
"""
        a, b = dict(x=740, y=300), dict(x=748, y=299)
        with battle(setup) as w:
            for point in (a, b, a):
                result = run_orders(w, order=dict(RETREAT, to=point, hp_lte=.8))
                self.assertEqual(result["stop_reason"], "hero_low_hp")
            self.assertFalse(w.actions or w.sent("configure_auto_pause"))
            manual = w.session.act([dict(cmd="move_hero", hero_id=4, **b)])
            self.assertTrue(manual["ok"])
            self.assertEqual(manual["results"][0]["data"]["rally_pos"], b)

    def test_pathfinder_exception_restores_the_original_cache(self):
        for command in ("get_state", "move_hero"):
            setup = HERO + LOW + f"""
h.teleport.disabled=true
local cache=G.waypoints_cache
before=function(cmd,p)
    if cmd=="{command}" and (type(p.retreat_probe)=="table" or cmd=="move_hero") then
        G.find_waypoints=function(self)
            self.waypoints_cache.touched=true
            self.waypoints_cache={{}}
            error("forced route failure")
        end
    end
end
after=function()
    assert(G.waypoints_cache==cache and not cache.touched)
    assert(not h.nav_rally.new and #h.nav_grid.waypoints==0)
end
"""
            with self.subTest(command=command), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w)
                self.assertEqual(caught.exception.code, "INTERNAL_ERROR")
                self.assertIn("forced route failure", str(caught.exception))
                self.assertEqual(len(w.sent("move_hero")), int(command == "move_hero"))
                self.assertEqual([g.get("initial") for g in w.guards], [True] if command == "move_hero" else [])
                self.assertIsNone(w.session._client._sock)
                w.session._client._sock = w  # Explicit new offline connection after failed execute.
                self.assertTrue(w.session._client.get_state()["paused"])

    def test_real_pathfinding_twice_without_preflight_mutation(self):
        setup = HERO + LOW + """
h.teleport.disabled=true
local GR=require("grid_db")
local route=GR.find_waypoints
local pos,rally,wp,center=h.pos,h.nav_rally.pos,h.nav_grid.waypoints,h.nav_rally.center
local count=0
local function untouched()
    assert(h.pos==pos and h.nav_rally.pos==rally and h.nav_grid.waypoints==wp)
    assert(h.nav_rally.center==center and h.nav_rally.new==false)
end
GR.find_waypoints=function(self,s,r,dest,terrain)
    untouched()
    assert(s~=pos and r~=rally)
    count=count+1
    return route(self,s,r,dest,terrain)
end
before=function(cmd)
    if cmd=="configure_auto_pause" or cmd=="move_hero" then
        untouched()
        assert(count==1)
    end
end
after=function(cmd)
    if cmd=="move_hero" then
        assert(count==2 and h.nav_rally.new and h.nav_grid.waypoints~=wp)
    end
end
"""
        with battle(setup) as w:
            row, = run_orders(w)["standing_orders"]["executed"]
            self.assertEqual(row["rally_pos"], POINT)

    def test_teleport_respects_native_range_and_destination(self):
        setup = HERO + LOW + 'require("grid_db").find_waypoints=function() return nil end\n'
        for gid in GAMES:
            with self.subTest(gid=gid), battle(setup, gid) as w:
                self.assertEqual(len(run_orders(w, order=dict(RETREAT, to=NEAR))["standing_orders"]["executed"]), 1)
            for change in ("h.teleport.disabled=true", "h.teleport.min_distance=10000"):
                with self.subTest(gid=gid, change=change), battle(setup + change, gid) as w:
                    order = dict(RETREAT, to=dict(near_tower="03", offset="center"))
                    self.assertEqual(run_orders(w, order=order)["standing_orders"]["handoff"], "UNREACHABLE_TARGET")
                    self.assertFalse(w.guards or w.sent("configure_auto_pause"))

    def test_illegal_point_never_arms_or_falls_back(self):
        for to in (dict(x=-999, y=-999), dict(NEAR, near_tower="T3"), dict(NEAR, path_index=909),
                   dict(NEAR, near_tower="missing")):
            with self.subTest(to=to), battle(HERO + LOW) as w:
                self.assertIn(run_orders(w, order=dict(RETREAT, to=to))["standing_orders"]["handoff"],
                              {"INVALID_TARGET", "INVALID_TERRAIN", "UNREACHABLE_TARGET"})
                self.assertFalse(w.guards or w.sent("configure_auto_pause"))
        # The first complete back step on this road is (720,542). Manual move
        # can shorten to another node. A standing order must refuse that change.
        setup = HERO + """
local GR=require("grid_db")
local valid=GR.cell_is_only
GR.cell_is_only=function(self,x,y,terrain)
    return x~=720 and valid(self,x,y,terrain)
end
"""
        with battle(setup) as w:
            self.assertFalse(run_orders(w, order=dict(RETREAT, to=NEAR))["standing_orders"]["executed"])
            self.assertFalse(w.guards or w.sent("configure_auto_pause"))
            manual = w.session._client.request("move_hero", dict(hero_id=4, **NEAR))
            self.assertNotEqual(manual["rally_pos"]["x"], 720)

    def test_write_time_terrain_route_and_anchor_drift_never_move(self):
        for to, change in [
            (POINT, 'require("grid_db").cell_is_only=function() return false end'),
            (POINT, 'h.teleport.disabled=true; require("grid_db").find_waypoints=function() return nil end'),
            (NEAR, 'c.tower.default_rally_pos=P.paths[1][1][56]'),
            (NEAR, 'c.tower.holder_id="3"'),
            (NEAR, 'c.pos=P.paths[1][1][69]'),
            (NEAR, 'store.entities[c.id]=nil;put("tower_archer_1","03")'),
            (NEAR, 'require("grid_db").cell_is_only=function() return false end'),
        ]:
            setup = HERO + LOW + f'before=function(cmd) if cmd=="move_hero" then {change} end end'
            with self.subTest(change=change), battle(setup) as w:
                original = w.session._client.get_state()["heroes"][0]["rally_pos"]
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w, order=dict(RETREAT, to=to))
                self.assertIn(caught.exception.code, {"STALE_PAUSE", "INVALID_TARGET", "INVALID_TERRAIN", "UNREACHABLE_TARGET"})
                self.assertIsNone(w.session._client._sock)
                w.session._client._sock = w
                self.assertEqual(w.session._client.get_state()["heroes"][0]["rally_pos"], original)
                self.assertEqual((len(w.sent("move_hero")), len(w.guards)), (1, 1))
                self.assertFalse(w.actions[-1]["ok"])


class SettlementTests(unittest.TestCase):
    def test_two_tick_upgrade_stops_immediately_for_an_unowned_risk(self):
        setup = HERO + ENEMY_ON_PATH + """
local step=simulation.do_tick
simulation.do_tick=function()
    if not store.paused then step();return end
    tick()
    if #removed==0 then
        sys:on_update(store.tick_length,store.tick_ts,store)
        h.health.hp=32
        %s
    else
        flush()
    end
end
"""
        for risk in ('enemy("enemy_wolf_small",P:get_end_node(1)-2)', ""):
            with self.subTest(risk=risk), battle(setup % risk) as w:
                q = queue(dict(UPGRADE, holder_id="03"), BUILD)
                if risk:
                    with self.assertRaises(BridgeCommandError) as caught:
                        run_orders(w, q)
                    report = caught.exception.detail["standing_orders"]
                    self.assertEqual(caught.exception.code, "UNSETTLED")
                    self.assertTrue(report["head_unconfirmed"])
                    self.assertIn("leak_danger", report["other_pause_reasons"])
                    self.assertEqual([a["cmd"] for a in w.actions], ["upgrade_tower"])
                    self.assertEqual(w.actions[0]["pulse_ticks"], 1)
                else:
                    report = run_orders(w, q)["standing_orders"]
                    self.assertEqual([r["cmd"] for r in report["executed"]], ["upgrade_tower", "move_hero", "build_tower"])
                    self.assertEqual(w.actions[0]["pulse_ticks"], 2)
                    self.assertEqual((w.actions[1]["trigger_tick"], w.actions[1]["tick"]), (302, 303))

    def test_triple_stop_retreat_before_click_before_purchase(self):
        setup = HERO + BLOCK + """
advance=function()
    if c.tower.blocked then h.health.hp=38; store.player_gold=300 end
end
"""
        with battle(setup) as w:
            report = run_orders(w, queue(BUILD), UNBLOCK)["standing_orders"]
            self.assertEqual([a["cmd"] for a in w.actions],
                             ["move_hero", "click_entity", "build_tower", "set_paused"])
            move = w.actions[0]
            self.assertEqual((move["pause_reason"], move["trigger_reason"]), ("tower_blocked", "hero_low_hp"))
            self.assertEqual(move["other_pause_reasons"], ["hero_low_hp", "gold_threshold"])
            self.assertEqual(report["resumes"], 1)
            self.assertAlmostEqual(w.guards[-1]["max_run_seconds"], 13 - w.actions[-1]["tick_ts"])

    def test_low_between_two_blockers_preempts_the_second(self):
        setup = HERO + BLOCK + 'block(put("tower_archer_1","04"))\n' + during_settlement("h.health.hp=31")
        with battle(setup) as w:
            report = run_orders(w, UNBLOCK, queue(BUILD))["standing_orders"]
            self.assertEqual([a["cmd"] for a in report["executed"]],
                             ["click_entity", "move_hero", "click_entity", "build_tower"])
            self.assertEqual(len({p["entity_id"] for p in w.sent("click_entity")}), 2)
            self.assertEqual(w.actions[1]["trigger_tick"], w.actions[0]["trigger_tick"] + 1)

    def test_inherited_pause_charges_only_new_microsteps(self):
        setup = HERO + BLOCK_SETUP + "advance=function(i) if i==177 then block(c) end end\n"
        for orders in ([UNBLOCK], [queue(BUILD), UNBLOCK]):
            with self.subTest(orders=orders), battle(setup + during_settlement("h.health.hp=20", 3)) as w:
                initial = w.session.execute(max_seconds=6, pause_on=["tower_blocked"])[0]
                self.assertEqual(initial["battle"]["tick"], 540)
                w.calls.clear()
                result = run_orders(w, *orders)
                self.assertEqual(result["standing_orders"]["handoff"], "max_run_seconds")
                self.assertEqual([a["tick"] for a in w.actions[:2]], [545, 545])
                self.assertEqual(w.actions[1]["trigger_tick"], 543)
                self.assertEqual(len(w.guards), 1)
                self.assertAlmostEqual(w.guards[0]["max_run_seconds"], 3 - (4 + len(orders)) / 60)
                self.assertIn(result["battle"]["tick"], [720, 721])

    def test_build_and_power_microsteps_on_each_vm(self):
        for gid, name, power in (("kr1", "tower_arcane_wizard", "teleport"),
                                 ("kr2", "tower_dwaarp", "drill"), ("kr3", "tower_arcane", "slumber")):
            item = dict(cmd="buy_tower_power", holder_id="04", power=power)
            setup = HERO + f"""
store.player_gold=2000
local t=put("{name}","04")
scripts[t]=coroutine.create(t.main_script.update)
"""
            for first in (BUILD, item):
                with self.subTest(gid=gid, first=first), battle(setup + during_settlement("h.health.hp=15"), gid) as w:
                    report = run_orders(w, queue(first, item), order=dict(RETREAT, to=NEAR))["standing_orders"]
                    self.assertEqual([a["cmd"] for a in w.actions],
                                     [first["cmd"], "move_hero", "buy_tower_power", "set_paused"])
                    self.assertEqual(report["remaining"], [])
                    self.assertEqual(report["executed"][1]["trigger_tick"], 302)
                    self.assertTrue(all(p.get("retreat_probe") for p in w.sent("get_state") if p.get("cards_only")))

    def test_borrowed_versus_explicit_build_completion(self):
        setup = HERO + """
advance=function()
    for _,e in pairs(store.entities) do
        if e.tower and e.tower.holder_id=="01" and e.template_name=="tower_archer_1" then h.health.hp=35 end
    end
end
"""
        for explicit in (False, True):
            with self.subTest(explicit=explicit), battle(setup) as w:
                triggers = [*DEFAULT_PAUSE_ON_EVENTS, "build_complete"] if explicit else None
                report = run_orders(w, queue(BUILD, UPGRADE), pause_on=triggers)["standing_orders"]
                self.assertEqual(report["remaining"], [UPGRADE] if explicit else [])
                self.assertEqual([a["cmd"] for a in report["executed"]],
                                 ["build_tower"] + ([] if explicit else ["move_hero", "upgrade_tower"]))
                if explicit:
                    self.assertEqual(report["other_pause_reasons"], ["build_complete"])
                    self.assertEqual(report["handoff"], "conflicting_pause")

    def test_leak_in_a_click_burst_stops_current_burst_and_reports_new_conflict(self):
        setup = HERO + BLOCK + ENEMY_ON_PATH + during_settlement(
            'h.health.hp=25;enemy("enemy_wolf_small",P:get_end_node(1)-2)', 2)
        for other in ([], [queue(BUILD)]):
            with self.subTest(other=other), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w, UNBLOCK, *other)
                report = caught.exception.detail["standing_orders"]
                self.assertEqual((caught.exception.code, report["resumes"]), ("UNSETTLED", 0))
                self.assertEqual([a["cmd"] for a in w.actions], ["click_entity"])
                self.assertIn("leak_danger", report["other_pause_reasons"])
                self.assertIn("hero_low_hp", report["other_pause_reasons"])
                self.assertEqual(w.actions[0]["receipt"]["retreat_hit"]["tick"], w.actions[0]["trigger_tick"] + 2)

    def test_short_lived_low_during_burst_is_not_ignored_or_replayed(self):
        setup = HERO + BLOCK + during_settlement("h.health.hp=22", 2) + during_settlement("h.health.hp=70", 3)
        with battle(setup) as w:
            report = run_orders(w, UNBLOCK)["standing_orders"]
            self.assertEqual((report["handoff"], report["resumes"]), ("stale_retreat", 0))
            self.assertEqual([a["cmd"] for a in w.actions], ["click_entity"])

    def test_budgets_and_watchdog_are_shared(self):
        setup = HERO + BLOCK + """
for i=1,16 do block(put("tower_archer_1","lock"..i)) end
for i=1,16 do put("tower_holder","lot"..i) end
advance=function() if c.tower.blocked then store.player_gold=2000 end end
""" + during_settlement("h.health.hp=35")
        items = [dict(BUILD, holder_id=f"lot{i}") for i in range(1, 17)]
        with battle(setup) as w:
            report = run_orders(w, UNBLOCK, queue(*items), max_seconds=20)["standing_orders"]
            self.assertEqual((report["handoff"], len(report["executed"])), ("action_limit", MAX_ACTIONS))
            self.assertEqual((len(w.sent("move_hero")), len(w.sent("click_entity")), report["remaining"]),
                             (1, 17, items[-2:]))
        with battle(HERO + """
advance=function()
    local t=E:get_template("tower_archer_1").tower
    store.player_gold=t.price
    t.price=t.price+1
    h.health.hp=35
end
""") as w:
            report = run_orders(w, queue(BUILD))["standing_orders"]
            self.assertEqual((report["handoff"], report["resumes"]), ("resume_limit", MAX_RESUMES))
            self.assertEqual(len(w.sent("move_hero")), 1)
        with battle(HERO + LOW) as w, patch("mcp_bridge.session.time.monotonic",
                                            side_effect=lambda: 2 if w.sent("move_hero") else 0):
            with self.assertRaises(BridgeCommandError) as caught:
                run_orders(w, queue(BUILD), watchdog_override=1)
            self.assertEqual(caught.exception.code, "WATCHDOG_TIMEOUT")
            self.assertEqual([a["cmd"] for a in w.actions], ["move_hero"])

    def test_low_during_native_burst_before_next_purchase(self):
        for orders in ([UNBLOCK], [queue(BUILD), UNBLOCK]):
            with self.subTest(orders=orders), battle(HERO + BLOCK + during_settlement("h.health.hp=35", 2)) as w:
                result = run_orders(w, *orders)
                report = result["standing_orders"]
                want = ["click_entity", "move_hero"] + (["build_tower"] if len(orders) == 2 else [])
                self.assertEqual([a["cmd"] for a in report["executed"]], want, report)
                click, move = w.actions[:2]
                self.assertEqual(move["tick"], click["tick"])
                self.assertEqual(move["trigger_tick"], click["trigger_tick"] + 2)
                self.assertEqual(move["trigger_reason"], "hero_low_hp")
                self.assertEqual(report["resumes"], 1)

    def test_low_during_upgrade_before_next_head(self):
        upgrade = dict(UPGRADE, holder_id="03")
        with battle(HERO + during_settlement("h.health.hp=40")) as w:
            result = run_orders(w, queue(upgrade, BUILD))
            report = result["standing_orders"]
            self.assertEqual([a["cmd"] for a in w.actions],
                             ["upgrade_tower", "move_hero", "build_tower", "set_paused"])
            self.assertEqual(report["remaining"], [])
            self.assertEqual(w.actions[0]["tick"], w.actions[1]["tick"])
            self.assertEqual(w.actions[1]["trigger_tick"], 302)
            self.assertEqual(report["resumes"], 1)

    def test_low_with_leak_during_settlement_vetoes_all_followups(self):
        with battle(HERO + ENEMY_ON_PATH + during_settlement(
                'h.health.hp=20;enemy("enemy_wolf_small",P:get_end_node(1)-3)')) as w:
            report = run_orders(w, queue(BUILD, dict(BUILD, holder_id="02")))["standing_orders"]
            self.assertEqual([a["cmd"] for a in w.actions], ["build_tower"])
            self.assertEqual(report["resumes"], 0)
            self.assertIn("leak_danger", report["other_pause_reasons"])

    def test_missing_conflict_on_fresh_read_cannot_erase_receipt_evidence(self):
        setup = HERO + ENEMY_ON_PATH + during_settlement(
            'h.health.hp=20;enemy("enemy_wolf_small",P:get_end_node(1)-3)')
        with battle(setup) as w:
            def inject(cmd, params, reply):
                if cmd == "get_state" and w.sent("build_tower"):
                    reply["data"]["other_pause_reasons"] = ["hero_low_hp"]
            w.inject = inject
            report = run_orders(w, queue(BUILD, UPGRADE))["standing_orders"]
            self.assertEqual([a["cmd"] for a in w.actions], ["build_tower"])
            self.assertIn("leak_danger", report["other_pause_reasons"])


class GuardAndReceiptTests(unittest.TestCase):
    def test_during_advance_death_or_prior_danger_veto_low_and_purchase(self):
        for change, reason in [
            ("h.health.dead=true;h.health.hp=0", "hero_died"),
            ("store.lives=19;h.health.hp=20", "life_lost"),
            ('enemy("enemy_wolf_small",P:get_end_node(1)-2);h.health.hp=30', "hero_low_hp"),
        ]:
            setup = HERO + ENEMY_ON_PATH + f"advance=function() {change} end"
            with self.subTest(change=change), battle(setup) as w:
                result = run_orders(w, queue(BUILD))
                self.assertEqual(result["stop_reason"], reason)
                self.assertEqual(result["standing_orders"]["resumes"], 0)
                self.assertEqual(result["standing_orders"]["remaining"], [BUILD])
                self.assertFalse(w.actions)

    def test_slot_ui_and_stale_frame_at_move_boundary(self):
        for change, code in [
            ("storage.active_slot_idx=1", "SLOT_1_PROTECTED"),
            ('storage.active_slot_idx="3"', "SLOT_3_REQUIRED"),
            ("storage.active_slot_idx=nil", "NO_ACTIVE_SLOT"),
            ("gui.notiview.hidden=false", "STALE_PAUSE"),
            ("store.paused=false", "STALE_PAUSE"),
            ("store.tick_ts=store.tick_ts+.01", "STALE_PAUSE"),
            ("tick()", "STALE_PAUSE"),
            ("store.lives=19", "STALE_PAUSE"),
            ("store.level_idx=4", "STALE_PAUSE"),
            ("bridge.event_log.next_seq=bridge.event_log.next_seq+1", "STALE_PAUSE"),
            ('bridge.tracker.other_pause_reasons={"leak_danger"}', "STALE_PAUSE"),
            ('enemy("enemy_wolf_small",P:get_end_node(1)-2)', "STALE_PAUSE"),
            ("h.health.hp=92", "STALE_PAUSE"),
            ("h.clone={}", "STALE_PAUSE"),
            ("h.health.dead=true", "HERO_DEAD"),
        ]:
            setup = HERO + ENEMY_ON_PATH + LOW + f'before=function(cmd) if cmd=="move_hero" then {change} end end'
            with self.subTest(change=change), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w, queue(BUILD))
                self.assertEqual(caught.exception.code, code)
                self.assertEqual([a["cmd"] for a in w.actions], ["move_hero"])
                self.assertEqual((w.actions[0]["ok"], w.actions[0]["error_code"]), (False, code))
                self.assertEqual(len(w.guards), 1)
                self.assertFalse(w.sent("build_tower"))

    def test_hero_must_still_be_healthy_when_arming(self):
        for when in ("configure_auto_pause", "set_paused"):
            setup = HERO + f'before=function(cmd) if cmd=="{when}" then h.health.hp=30 end end'
            with self.subTest(when=when), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w)
                self.assertEqual(caught.exception.code, "STALE_PAUSE")
                self.assertIsNone(w.session._client._sock)
                w.session._client._sock = w  # Explicit new offline connection after failed execute.
                self.assertTrue(w.session._client.get_state()["paused"])
                self.assertFalse(w.actions)

    def test_invalid_or_missing_witness_vetoes_everything(self):
        for corrupt in (lambda d: d.pop("retreat_hit"), lambda d: d["retreat_hit"].update(hero_id=99),
                        lambda d: d["retreat_hit"].update(tick=9999), lambda d: d["retreat_hit"].update(hp=85),
                        lambda d: d["last_auto_pause"]["detail"].update(hero_id=99),
                        lambda d: d["heroes"][0].update(is_clone=True)):
            with self.subTest(corrupt=corrupt), battle(HERO + LOW) as w:
                w.inject = lambda c, p, r: corrupt(r["data"]) if p.get("poll_epoch") else None
                report = run_orders(w, queue(BUILD))["standing_orders"]
                self.assertIn(report["handoff"], {"stale_retreat", "INVALID_TARGET"})
                self.assertFalse(w.actions)
                self.assertEqual(len(w.guards), 1)

    def test_corrupt_receipt_or_fresh_board_never_accepts_a_move(self):
        changes = {
            "move_hero": [
                lambda d: d["receipt"].update(hero_id=1), lambda d: d.update(hero_id=1),
                lambda d: d["receipt"].update(tick=222), lambda d: d["receipt"].update(event_seq=1000),
                lambda d: d.pop("rally_pos"), lambda d: d["rally_pos"].update(y=0),
                lambda d: d["receipt"]["rally_pos"].update(x=720.001),
                lambda d: d.update(near_tower="T3"), lambda d: d.update(offset="center"),
            ],
            "get_state": [
                lambda d: d["heroes"][0]["rally_pos"].update(x=500),
                lambda d: d["heroes"][0].update(dead=True), lambda d: d["heroes"][0].update(is_clone=True),
                lambda d: d["retreat_rally"].update(x=720.001), lambda d: d.pop("retreat_rally"),
                lambda d: d["battle"].update(tick=309), lambda d: d.update(paused=False),
                lambda d: d.update(event_seq=65), lambda d: d.pop("last_auto_pause"),
            ],
        }
        for stage, cases in changes.items():
            for corrupt in cases:
                with self.subTest(stage=stage, corrupt=corrupt), battle(HERO + LOW) as w:
                    def inject(cmd, params, reply):
                        if cmd == stage and w.sent("move_hero"):
                            corrupt(reply["data"])
                    w.inject = inject
                    with self.assertRaises(BridgeCommandError) as caught:
                        run_orders(w, queue(BUILD), order=dict(RETREAT, to=NEAR))
                    self.assertEqual(caught.exception.code, "UNSETTLED")
                    report = caught.exception.detail["standing_orders"]
                    self.assertTrue(report["move_unconfirmed"])
                    self.assertEqual((report["executed"], report["remaining"], report["resumes"]), ([], [BUILD], 0))
                    self.assertEqual((len(w.sent("move_hero")), len(w.guards)), (1, 1))
                    self.assertFalse(w.actions[0]["ok"])
                    self.assertNotIn("status", w.actions[0])

    def test_lost_move_receipt_after_purchase_or_confirmation_read(self):
        for loss in ("disconnect", "malformed", "missing", "read"):
            with self.subTest(loss=loss), battle(HERO + during_settlement("h.health.hp=11")) as w:
                def disrupt(cmd, params, reply):
                    if cmd == "move_hero":
                        if loss == "disconnect":
                            raise OSError("reply lost")
                        if loss == "malformed":
                            reply["id"] = -1
                        if loss == "missing":
                            reply["data"].pop("receipt")
                    if loss == "read" and cmd == "get_state" and w.sent("move_hero"):
                        raise OSError("lost confirmation")
                w.inject = disrupt
                with self.assertRaises(BridgeCommandError) as caught:
                    run_orders(w, queue(BUILD, UPGRADE))
                self.assertEqual(caught.exception.code, "CONNECTION_LOST" if loss == "read" else "RECEIPT_UNAVAILABLE")
                report = caught.exception.detail["standing_orders"]
                self.assertTrue(report["move_unconfirmed"])
                self.assertEqual((len(report["executed"]), report["resumes"], report["remaining"]), (1, 0, [UPGRADE]))
                self.assertEqual([a["cmd"] for a in w.actions], ["build_tower", "move_hero"])
                self.assertEqual((len(w.sent("move_hero")), len(w.guards)), (1, 1))
                self.assertIsNone(w.session._running_config)
                if loss != "read":
                    self.assertEqual(w.actions[1]["settlement"], "unknown")

    def test_new_risk_before_resume_does_not_replay_a_confirmed_retreat(self):
        setup = HERO + ENEMY_ON_PATH + LOW + """
before=function(cmd,p)
    if cmd=="set_paused" and not p.pause_guard.initial then enemy("enemy_wolf_small",P:get_end_node(1)-2) end
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                run_orders(w)
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            report = caught.exception.detail["standing_orders"]
            self.assertEqual((report["resumes"], len(w.sent("move_hero"))), (0, 1))
            self.assertEqual(report["executed"][0]["status"], "move_accepted")
            self.assertIsNone(w.session._client._sock)
            w.session._client._sock = w
            self.assertTrue(w.session._client.get_state()["paused"])

    def test_native_proof_expired_at_handoff(self):
        setup = HERO + LOW + """
after=function(cmd)
    if cmd=="get_events" then assert(not bridge.tracker.retreat) end
end
"""
        with battle(setup) as w:
            run_orders(w)
            self.assertNotIn("retreat_hit", w.session._client.get_state(retreat_probe=True))
            with self.assertRaises(BridgeCommandError) as caught:
                w.session._client.request("move_hero", w.sent("move_hero")[0])
            self.assertEqual(caught.exception.code, "STALE_PAUSE")

    def test_owner_disconnect_disarms_both_borrowed_watches(self):
        # Exercise poll_clients with in-memory socket doubles. Other clients
        # cannot reuse this owner's frame or cancel it by disconnecting.
        setup = HERO + """
store.player_gold=0
local closed={receive=function() return nil,"closed" end,close=function() end}
local owner={sock=closed,in_buf="",out_buf=""}
local process=bridge.process_line
bridge.process_line=function(line) return process(line,owner) end
after=function(cmd,p)
    if cmd=="set_paused" and p.pause_guard and p.pause_guard.initial then
        assert(bridge.tracker.retreat.owner==owner and bridge.tracker.queue_wait)
        local stale=bridge.dispatch_request({cmd=cmd,params=p},{})
        assert(not stale.ok and stale.error.code=="STALE_PAUSE")
        bridge.clients={{sock=closed,in_buf="",out_buf=""}}
        poll()
        assert(bridge.tracker.retreat and bridge.tracker.queue_wait and not store.paused)
        bridge.clients={owner}
        poll()
        assert(not bridge.tracker.retreat and not bridge.tracker.queue_wait)
        assert(store.paused and bridge.tracker.was_paused and not bridge.tracker.last_auto_pause)
        -- Only an explicit command from a new connection may advance again.
        assert(bridge.dispatch_request({cmd="set_paused",params={paused=false}},{}).ok)
    end
end
advance=function() store.player_gold=200;h.health.hp=25 end
"""
        with battle(setup) as w:
            report = run_orders(w, queue(BUILD))["standing_orders"]
            self.assertEqual((report["handoff"], report["remaining"]), ("max_run_seconds", [BUILD]))
            self.assertFalse(w.actions)

    def test_route_returning_a_different_endpoint_is_not_a_valid_path(self):
        setup = HERO + LOW + """
h.teleport.disabled=true
local GR=require("grid_db")
local route=GR.find_waypoints
local cache=GR.waypoints_cache
local saved=cache.path
after=function() assert(GR.waypoints_cache==cache and cache.path==saved) end
GR.find_waypoints=function(self,s,r,dest,terrain)
    local wp=route(self,s,r,dest,terrain)
    wp[#wp].x=wp[#wp].x+1
    return wp
end
"""
        with battle(setup) as w:
            self.assertEqual(run_orders(w)["standing_orders"]["handoff"], "UNREACHABLE_TARGET")
            self.assertFalse(w.sent("configure_auto_pause") or w.guards)
