"""P3b offline NDJSON. Native path/grid, Power2Button, entity templates and settlement ticks."""

import asyncio
import json
import unittest
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from mcp_bridge.server import create_server
from tactics.bridge_client import BridgeCommandError
from tactics.executor import MAX_ACTIONS, MAX_RESUMES
from tests.support.luajit import ENEMY_ON_PATH, GAMES
from tests.support.orders import BLOCK, BLOCK_SETUP, BUILD, UNBLOCK, UPGRADE, battle, queue

SAFE = ["leak_danger", "hero_died", "hero_ready", "life_lost", "tower_blocked", "tower_destroyed"]
POINTS = {"kr1": (742, 514), "kr2": (671, 261), "kr3": (821, 469)}


def spec(game="kr1", **changes):
    x, y = POINTS[game]
    return dict(type="reinforcements", ability_id="power_2", slot=2, condition="blocked_ground",
                path_index=1, node_min=68, node_max=75, x=x, y=y, radius=32,
                min_enemies=1, max_actions=1) | changes


def execute(w, *others, order=None, **kw):
    kw.setdefault("max_seconds", 1)
    kw.setdefault("pause_on", SAFE)
    return w.session.execute(standing_orders=[*others, order or spec()], **kw)[0]


# Real GUI classes and native fire/set_mode/is_disabled. Only stub the renderer,
# GUI mouse reset and insertion sink. Use intentionally different game and tick clocks.
SETUP = """
package.loaded.utf8={}
local GG=require("game_gui")
local btn={mode="default", cooldown_time=10, cooldown_view={scale={}}, mask={}, animations={cooldown={}},
    enable=function(self) self._disabled=false end, disable=function(self) self._disabled=true end}
setmetatable(btn,{__index=Power2Button})
gui.power_2=btn
GG.game=game
function GG:set_mode() end
local spawned={}
function simulation:insert_entity(e)
    spawned[#spawned+1]={name=e.template_name,center=e.nav_rally.center}
end
store.ts=store.tick_ts-0.25
local clock=simulation.do_tick
simulation.do_tick=function()
    clock()
    store.ts=store.tick_ts-0.25
end
level_paths(2)
""" + ENEMY_ON_PATH + """
local kind=({kr1="enemy_brigand",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME]
local e=enemy(kind,70)
local ally=spawn(E.entities.tower_barrack_1.barrack.soldier_type)
ally.pos=e.pos
ally.health.hp=ally.health.hp_max
local function block_unit() e.enemy.blockers={ally.id} end
advance=function(i) if i==1 then block_unit() end end
"""
HERO = """
local h=spawn("hero_magnus")
h.hero.fn_level_up(h,store)
h.health.hp,h.health.hp_max=100,100
h.pos=P.paths[1][1][40]
h.nav_rally.pos=h.pos
assert(h.id==6)
"""
RETREAT = dict(type="hero_retreat", hero_id=6, hp_lte=.4, to=dict(x=742, y=514), max_actions=1)


def during_settlement(change):
    return f"""
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused then {change} end
end
"""


class ReinforcementTests(unittest.TestCase):
    def test_four_tools_and_strict_binding(self):
        with battle(SETUP) as w:
            server, _ = create_server(session=w.session)
            self.assertEqual(sorted(t.name for t in asyncio.run(server.list_tools())),
                             ["act", "execute", "inspect", "observe"])
            for bad in [spec(ability_id="power_1"), spec(ability_id="power_3"), spec(slot=3),
                        spec(slot="2"), spec(slot=2.0), spec(condition="leak_danger"), spec(x="742"),
                        spec(path_index=False), spec(node_max=67), spec(min_enemies=0), spec(radius=0),
                        spec(max_actions=9), spec(max_actions=True), spec(near_tower="03"),
                        *[{k: v for k, v in spec().items() if k != missing} for missing in spec()]]:
                with self.subTest(bad=bad), self.assertRaisesRegex(ToolError, "standing_orders"):
                    asyncio.run(server.call_tool("execute", {"standing_orders": [bad]}))
            for missing in SAFE:
                with self.subTest(missing=missing), self.assertRaises(BridgeCommandError):
                    execute(w, pause_on=[p for p in SAFE if p != missing])
            with self.assertRaises(BridgeCommandError):
                execute(w, spec())
            for bad in [spec(x=float("inf")), spec(y=float("nan")), spec(radius=float("inf"))]:
                with self.assertRaises(BridgeCommandError):
                    execute(w, order=bad)
            self.assertFalse(w.calls)
            reply = asyncio.run(server.call_tool("execute", {"standing_orders": [spec()],
                                                             "pause_on": SAFE, "max_seconds": 1}))
            self.assertFalse(reply.is_error, reply.content)
            self.assertEqual(json.loads(reply.content[0].text)["standing_orders"]["executed"][0]["slot"], 2)

    def test_no_guard_in_act_and_no_private_probe_in_legacy_advance(self):
        with battle(SETUP) as w:
            with self.assertRaises(BridgeCommandError):
                w.session.act([dict(cmd="cast_ability", ability_id="power_2", x=742, y=514,
                                    pause_guard={"reinforcements": spec()})])
            for orders in (None, []):
                result = w.session.execute(max_seconds=1, pause_on=SAFE, standing_orders=orders)[0]
                self.assertNotIn("standing_orders", result)
            self.assertNotIn("reinforcement_probe", json.dumps(w.calls))
            self.assertFalse(w.sent("cast_ability"))

    def test_native_fire_same_paused_frame_on_all_titles(self):
        setup = SETUP + """
local nodes,tiles=0,0
local G=require("grid_db")
local nearby,land=P.valid_node_nearby,G.cell_is_only
function P:valid_node_nearby(x,y,r,f)
    assert(f==NF_RALLY and not r and x==e.pos.x and y==e.pos.y)
    nodes=nodes+1
    return nearby(self,x,y,r,f)
end
function G:cell_is_only(x,y,f)
    assert(f==bit.bor(TERRAIN_LAND,TERRAIN_ICE) and x==e.pos.x and y==e.pos.y)
    tiles=tiles+1
    return land(self,x,y,f)
end
store.level={fn_can_power=function() error("must not run level action hooks") end}
after=function(cmd,p)
    if cmd=="get_state" and type(p.reinforcement_probe)=="table" then
        assert(nodes==1 and tiles==1 and #spawned==0)
    elseif cmd=="cast_ability" then
        assert(nodes>=2 and tiles==nodes and store.paused and store.tick==301)
        assert(btn.mode=="cooldown" and btn:is_disabled() and btn.cooldown_view.start_ts==store.ts)
        assert(#spawned==2)
        for _,v in ipairs(spawned) do assert(v.center.x==p.x and v.center.y==p.y) end
    end
end
"""
        for game in GAMES:
            with self.subTest(game=game), battle(setup, game) as w:
                report = execute(w, order=spec(game))["standing_orders"]
                cast, = report["executed"]
                self.assertEqual((cast["status"], cast["slot"], cast["ability_id"]), ("cast_confirmed", 2, "power_2"))
                self.assertEqual((cast["tick"], cast["trigger_tick"], cast["trigger"]["blocker_id"]), (301, 301, 5))
                self.assertEqual((cast["x"], cast["y"]), POINTS[game])
                self.assertEqual(cast["start_ts"], cast["game_ts"])
                row, resume = w.actions
                self.assertAlmostEqual(row["tick_ts"] - cast["start_ts"], .25)
                self.assertEqual((row["source"], row["status"]), ("standing_order", "cast_confirmed"))
                self.assertEqual(row["receipt"]["reinforcement_hit"], cast["trigger"])
                self.assertEqual((resume["tick"], resume["tick_ts"]), (301, row["tick_ts"]))
                self.assertAlmostEqual(w.guards[-1]["max_run_seconds"], 11 - resume["tick_ts"])
                self.assertEqual(report["remaining_actions"], {"reinforcements": 0})

    def test_intercept_count_and_inclusive_nodes_on_all_titles(self):
        setup = SETUP + """
local other=enemy(kind,70)
e.nav_path.ni,other.nav_path.ni=67,75
advance=function() e.nav_path.ni=68 end
"""
        for game in GAMES:
            with self.subTest(game=game), battle(setup, game) as w:
                order = spec(game, condition="ground_intercept", min_enemies=2)
                hit = execute(w, order=order)["standing_orders"]["executed"][0]["trigger"]
                self.assertEqual(hit, dict(tick=301, condition="ground_intercept", count=2, path_index=1,
                                           enemy_id=4, node_index=68))

    def test_reject_non_targets_without_touching_leak_tracking(self):
        common = [
            "e.health.dead=true", "e.health.hp=0", "e.vis.flags=bit.bor(e.vis.flags,F_FLYING)",
            "e.vis.bans=bit.bor(e.vis.bans,F_BLOCK)", "e.count_group={in_limbo=true}",
            "e.nav_path.ni=76", "e.nav_path.pi=2", "e.pos={x=e.pos.x+24,y=e.pos.y+24}",
        ]
        cases = {
            "blocked_ground": common + ["ally.health.dead=true", "ally.health.hp=0", "ally.vis.flags=0",
                                        "e.enemy.blockers={444444}", "e.enemy.blockers={}"],
            "ground_intercept": common + ["block_unit()", "e.unit.is_stunned=true", "e.motion.max_speed=0"],
        }
        changes = [change for rows in cases.values() for change in rows]
        setup = SETUP + """
poll()
local tracks,alerts=bridge.tracker.leak_tracks,bridge.tracker.leak_alert_tier
local index,flags=0,ally.vis.flags
local cases={""" + ",".join("function() " + s + " end" for s in changes) + """}
before=function(cmd,p)
    store.entities[e.id]=nil
    e=enemy(kind,70)
    ally.health.dead,ally.health.hp,ally.vis.flags=false,100,flags
    if p.reinforcement_probe.condition=="blocked_ground" then block_unit() end
    index=index+1
    cases[index]()
end
after=function()
    assert(tracks==bridge.tracker.leak_tracks and alerts==bridge.tracker.leak_alert_tier)
    assert(not next(tracks) and not next(alerts) and #spawned==0)
end
"""
        for game in GAMES:
            with self.subTest(game=game), battle(setup, game) as w:
                for cond, rows in cases.items():
                    for change in rows:
                        probe = w.session._client.get_state(reinforcement_probe=spec(game, condition=cond))
                        self.assertIs(probe["reinforcement"]["matched"], False, (game, cond, change))

    def test_preflight_hands_back_without_configuration(self):
        for change, order, reason in [
            ("block_unit()", spec(), "reinforcements_ready"),
            ("", spec(condition="ground_intercept"), "reinforcements_ready"),
            ("", spec(x=-1000, y=-1000), "INVALID_TERRAIN"),
            ("", spec(node_max=100000), "INVALID_TARGET"),
            ("", spec(path_index=666), "INVALID_TARGET"),
            ("P.valid_node_nearby=function() return 1 end", spec(), "INVALID_TERRAIN"),
            ("G.cell_is_only=function() return false end", spec(), "INVALID_TERRAIN"),
            ("NF_RALLY=nil", spec(), "INVALID_TERRAIN"),
            ("TERRAIN_ICE=nil", spec(), "INVALID_TERRAIN"),
            ("gui.power_1=btn", spec(), "ABILITY_UNAVAILABLE"),
            ("gui.power_3=btn", spec(), "ABILITY_UNAVAILABLE"),
            ("btn.fire=PowerButton.fire", spec(), "ABILITY_UNAVAILABLE"),
            ('btn.mode="locked"', spec(), "ABILITY_UNAVAILABLE"),
            ("btn.cooldown_time=0", spec(), "ABILITY_UNAVAILABLE"),
        ]:
            with self.subTest(change=change, order=order), battle(SETUP + change) as w:
                report = execute(w, queue(BUILD), order=order)["standing_orders"]
                self.assertEqual((report["handoff"], report["remaining"]), (reason, [BUILD]))
                self.assertEqual(report["remaining_actions"]["reinforcements"], 1)
                self.assertTrue(all(cmd in ("get_state", "get_events") for cmd, _ in w.calls))

    def test_ready_on_arming_or_resume_is_not_an_edge(self):
        for when in ("configure_auto_pause", "set_paused"):
            with self.subTest(when=when), battle(SETUP + f'before=function(cmd) if cmd=="{when}" then block_unit() end end') as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    execute(w)
                self.assertEqual(caught.exception.code, "STALE_PAUSE")
                self.assertFalse(w.sent("cast_ability"))

    def test_cooldown_rearms_only_within_call_cap(self):
        setup = SETUP + """
btn.cooldown_time=.15
block_unit()
btn:set_mode("cooldown")
advance=function()
    if btn.mode=="cooldown" and store.ts-btn.cooldown_view.start_ts>=btn.cooldown_time then
        btn:set_mode("ready")
    end
end
"""
        with battle(setup) as w:
            report = execute(w, order=spec(max_actions=2))["standing_orders"]
            first, second = report["executed"]
            self.assertEqual((first["used"], second["used"], report["resumes"]), (1, 2, 2))
            self.assertGreater(first["tick"], 301)
            self.assertGreaterEqual(second["start_ts"] - first["start_ts"], .15)
            self.assertEqual([guard["reinforcements"]["used"] for guard in w.guards], [0, 1, 2])
            for guard in w.guards:
                self.assertAlmostEqual(guard["max_run_seconds"] + guard["tick_ts"], 11)
            self.assertEqual(report["remaining_actions"]["reinforcements"], 0)
            self.assertEqual(report["handoff"], "max_run_seconds")

    def test_ground_and_air_leaks_same_as_legacy_including_next_alert(self):
        setup = SETUP + """
advance=function()
    block_unit()
    if store.tick==301 then
        local air=enemy(kind,P:get_end_node(1)-1)
        air.vis.flags=bit.bor(air.vis.flags,F_FLYING)
        enemy(kind,P:get_end_node(1)-3)
    end
end
"""
        def collect(armed):
            with battle(setup) as w:
                first = w.session.execute(max_seconds=1, pause_on=SAFE, standing_orders=[spec()] if armed else None)[0]
                if armed:
                    report = first["standing_orders"]
                    self.assertEqual(report["handoff"], "conflicting_pause")
                    self.assertIn("reinforcements_ready", report["other_pause_reasons"])
                second = w.session.execute(max_seconds=1, pause_on=SAFE)[0]
                self.assertFalse(w.actions)
                for result in (first, second):
                    self.assertEqual(result["stop_reason"], "leak_danger")
                return [r["last_auto_pause"] for r in (first, second)]

        legacy = collect(False)
        self.assertEqual({lap["detail"]["flying"] for lap in legacy}, {True, False})
        self.assertEqual(collect(True), legacy)

    def test_compound_stops_veto_all_automatic_commands(self):
        for change, reason in [
            ("store.lives=19", "life_lost"), ("h.health.dead=true;h.health.hp=0", "hero_died"),
            ("enemy(kind,P:get_end_node(1)-3)", "leak_danger"),
        ]:
            with self.subTest(change=change), battle(SETUP + HERO + f"advance=function() block_unit(); {change} end") as w:
                result = execute(w, RETREAT, queue(BUILD), UNBLOCK)
                self.assertEqual(result["stop_reason"], reason)
                self.assertEqual(result["standing_orders"]["remaining"], [BUILD])
                self.assertFalse(w.actions)
        with battle(SETUP) as w:
            report = execute(w, pause_on=SAFE + ["new_enemy_type"])["standing_orders"]
            self.assertEqual(report["resumes"], 0)
            self.assertFalse(w.actions)

    def test_four_orders_priority_and_budget(self):
        setup = SETUP + HERO + BLOCK + """
advance=function()
    if c.tower.blocked then h.health.hp=38; store.player_gold=300; block_unit() end
end
"""
        with battle(setup) as w:
            report = execute(w, queue(BUILD), UNBLOCK, RETREAT, max_seconds=3)["standing_orders"]
            self.assertEqual([a["cmd"] for a in w.actions],
                             ["move_hero", "cast_ability", "click_entity", "build_tower", "set_paused"])
            self.assertEqual((w.actions[1]["pause_reason"], w.actions[1]["trigger_reason"]),
                             ("tower_blocked", "reinforcements_ready"))
            self.assertEqual(report["remaining_actions"], {"reinforcements": 0, "hero_retreat": 0})
            self.assertEqual((report["resumes"], report["remaining"]), (1, []))
            self.assertAlmostEqual(w.guards[-1]["max_run_seconds"], 13 - w.actions[-1]["tick_ts"])

    def test_borrowed_wakes_inside_burst_and_purchase_in_priority_order(self):
        for setup, orders, want in [
            (BLOCK, [UNBLOCK], ["click_entity", "cast_ability"]),
            (BLOCK, [UNBLOCK, RETREAT, queue(BUILD)], ["click_entity", "move_hero", "cast_ability", "build_tower"]),
            ("", [queue(BUILD)], ["build_tower", "cast_ability"]),
            ("", [RETREAT, queue(dict(UPGRADE, holder_id="03"), BUILD)], [
                "upgrade_tower", "move_hero", "cast_ability", "build_tower"]),
        ]:
            change = "block_unit()" + ("; h.health.hp=30" if RETREAT in orders else "")
            scenario = SETUP + HERO + "advance=nil\n" + setup + during_settlement(change)
            with self.subTest(want=want), battle(scenario) as w:
                report = execute(w, *orders, max_seconds=3)["standing_orders"]
                self.assertEqual([r["cmd"] for r in report["executed"]], want)
                cast = w.actions[want.index("cast_ability")]
                self.assertEqual(cast["trigger_tick"], w.actions[0]["trigger_tick"] + 1)
                self.assertEqual(cast["tick"], w.actions[0]["tick"])
                self.assertAlmostEqual(w.guards[-1]["max_run_seconds"], 13 - w.actions[-1]["tick_ts"])

    def test_settlement_leak_veto_even_when_erased_on_fresh_read(self):
        for hide in (False, True):
            setup = SETUP + HERO + "advance=nil\n" + during_settlement(
                "block_unit(); h.health.hp=30; enemy(kind,P:get_end_node(1)-3)")
            with self.subTest(hide=hide), battle(setup) as w:
                def inject(cmd, params, resp):
                    if hide and cmd == "get_state" and w.sent("build_tower"):
                        resp["data"]["other_pause_reasons"].remove("leak_danger")
                w.inject = inject
                report = execute(w, RETREAT, queue(BUILD, UPGRADE))["standing_orders"]
                self.assertEqual([a["cmd"] for a in w.actions], ["build_tower"])
                self.assertEqual(report["resumes"], 0)
                self.assertIn("leak_danger", report["other_pause_reasons"])


    def test_cast_boundary_rechecks_terrain_witness_and_slot(self):
        for change, code in [
            ("storage.active_slot_idx=1", "SLOT_1_PROTECTED"), ('storage.active_slot_idx="3"', "SLOT_3_REQUIRED"),
            ("storage.active_slot_idx=nil", "NO_ACTIVE_SLOT"), ("gui.notiview.hidden=false", "STALE_PAUSE"),
            ("store.paused=false", "STALE_PAUSE"), ("store.tick_ts=store.tick_ts+.01", "STALE_PAUSE"),
            ("store.ts=store.ts+.01", "STALE_PAUSE"),
            ("tick()", "STALE_PAUSE"), ("store.lives=19", "STALE_PAUSE"),
            ("store.level_idx=3", "STALE_PAUSE"), ("bridge.event_log.next_seq=45", "STALE_PAUSE"),
            ("e.enemy.blockers={}", "STALE_PAUSE"), ("ally.health.dead=true", "STALE_PAUSE"),
            ("e.vis.flags=bit.bor(e.vis.flags,F_FLYING)", "STALE_PAUSE"),
            ("e.vis.bans=bit.bor(e.vis.bans,F_BLOCK)", "STALE_PAUSE"),
            ("enemy(kind,P:get_end_node(1)-2)", "STALE_PAUSE"),
            ("btn:set_mode('cooldown')", "STALE_PAUSE"), ("gui.power_3=btn", "STALE_PAUSE"),
            ("P.valid_node_nearby=function() return false end", "INVALID_TERRAIN"),
            ("G.cell_is_only=function() return false end", "INVALID_TERRAIN"),
        ]:
            setup = SETUP + f"""
before=function(cmd) if cmd=="cast_ability" then {change} end end
after=function() assert(#spawned==0) end
"""
            with self.subTest(change=change), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    execute(w, queue(BUILD), order=spec(max_actions=2))
                self.assertEqual(caught.exception.code, code)
                self.assertEqual([a["cmd"] for a in w.actions], ["cast_ability"])
                self.assertFalse(w.actions[0]["ok"])
                self.assertEqual(len(w.guards), 1)

    def test_lua_hard_lock_even_for_mixed_aliases_or_tampered_guard(self):
        setup = SETUP + """
local process=bridge.process_line
bridge.process_line=function(line)
    local req=_REAL_JSON.decode(line)
    if req.cmd=="cast_ability" then
        local p=req.params
        CHANGE
        line=_REAL_JSON.encode(req)
    end
    local reply=process(line)
    assert(#spawned==0)
    return reply
end
"""
        for change in [
            'p.ability_id="power_1"', 'p.ability_id="power_3"', 'p.ability_id="2"', "p.ability_id=nil",
            "p.slot=1", "p.slot=3", 'p.slot="2"', "p.slot=nil", "p.x=p.x+0.01", "p.pause_guard=nil",
            "p.pause_guard.reinforcements=nil", "p.pause_guard.reinforcements.used=1",
            'p.pause_guard.reinforcements.ability_id="power_1"', "p.pause_guard.reinforcements.slot=3",
            "p.pause_guard.reinforcement_hit.enemy_id=0", "p.pause_guard.reinforcements.radius=1000",
        ]:
            with self.subTest(change=change), battle(setup.replace("CHANGE", change)) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    execute(w)
                self.assertIn(caught.exception.code, ("STALE_PAUSE", "INVALID_PARAMS"))
                self.assertEqual(len(w.guards), 1)

    def test_corrupt_receipt_or_fresh_board_is_never_cast_confirmed(self):
        changes = {
            "cast_ability": [
                lambda d: d.update(ability_id="power_3"), lambda d: d.update(slot=1),
                lambda d: d["target"].update(y=500), lambda d: d["ability"].update(usable=True),
                lambda d: d["receipt"].pop("cast"), lambda d: d["receipt"].update(tick=302),
                lambda d: d["receipt"]["cast"].update(x=742.001), lambda d: d["receipt"]["cast"].update(slot=1),
                lambda d: d["receipt"]["cast"].update(start_ts=10), lambda d: d["receipt"]["cast"].pop("game_ts"),
                lambda d: d["receipt"].pop("reinforcement_hit"),
                lambda d: d["receipt"]["cast"].update(used=True),
            ],
            "get_state": [
                lambda d: d.update(event_epoch=4), lambda d: d.update(paused=False), lambda d: d.update(event_seq=77),
                lambda d: d["battle"].update(tick=302), lambda d: d["reinforcement"].pop("start_ts"),
                lambda d: d["reinforcement"].update(used=2), lambda d: d["reinforcement"].update(game_ts=0),
                lambda d: d["abilities"][0].update(mode="default"), lambda d: d["abilities"][0].update(usable=True),
                lambda d: d["abilities"][0].update(cooldown_remaining=0), lambda d: d.update(abilities=[]),
                lambda d: d["reinforcement"].update(used=True), lambda d: d.update(event_seq=True),
            ],
        }
        for stage, cases in changes.items():
            for i, corrupt in enumerate(cases):
                with self.subTest(stage=stage, case=i), battle(SETUP) as w:
                    def inject(cmd, params, reply):
                        if cmd == stage and w.sent("cast_ability"):
                            corrupt(reply["data"])
                    w.inject = inject
                    with self.assertRaises(BridgeCommandError) as caught:
                        execute(w, queue(BUILD), order=spec(max_actions=2))
                    self.assertEqual(caught.exception.code, "UNSETTLED")
                    self.assert_unknown(w, caught.exception)

    def assert_unknown(self, w, exc):
        report = exc.detail["standing_orders"]
        self.assertTrue(report["cast_unconfirmed"])
        self.assertEqual(report["remaining_actions"]["reinforcements"], 0)
        self.assertEqual((report["executed"], report["remaining"], report["resumes"]), ([], [BUILD], 0))
        self.assertEqual((len(w.sent("cast_ability")), len(w.guards)), (1, 1))
        action, = w.actions
        self.assertEqual((action["source"], action["settlement"]), ("standing_order", "unknown"))
        self.assertIs(action["cast_unconfirmed"], True)
        self.assertFalse(action["ok"])
        self.assertNotIn("status", action)
        self.assertIsNone(w.session._running_config)

    def test_lost_receipt_disconnected_board_and_native_failure_never_retry(self):
        for loss in ("disconnect", "malformed", "missing", "read", "native_no_cooldown", "native_error"):
            setup = SETUP
            if loss == "native_no_cooldown":
                setup += "Power2Button.fire=function() end"
            elif loss == "native_error":
                setup += 'local fire=btn.fire; Power2Button.fire=function(...) fire(...); error("after insert") end'
            with self.subTest(loss=loss), battle(setup) as w:
                def disrupt(cmd, params, reply):
                    if cmd == "cast_ability":
                        if loss == "disconnect":
                            raise OSError("reply lost")
                        if loss == "malformed":
                            reply["id"] = -1
                        if loss == "missing":
                            reply["data"].pop("receipt")
                    if loss == "read" and cmd == "get_state" and w.sent("cast_ability"):
                        raise OSError("lost confirmation")
                w.inject = disrupt
                with self.assertRaises(BridgeCommandError) as caught:
                    execute(w, queue(BUILD), order=spec(max_actions=2))
                self.assert_unknown(w, caught.exception)
                self.assertIsNone(w.session._client._sock)

    def test_risk_before_resume_after_good_cast(self):
        setup = SETUP + """
before=function(cmd,p)
    if cmd=="set_paused" and not p.pause_guard.initial then enemy(kind,P:get_end_node(1)-2) end
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                execute(w, order=spec(max_actions=2))
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            report = caught.exception.detail["standing_orders"]
            self.assertEqual((report["resumes"], report["executed"][0]["status"]), (0, "cast_confirmed"))
            self.assertEqual(len(w.sent("cast_ability")), 1)
            self.assertIn("leak_danger", report["other_pause_reasons"])

    def test_expire_unused_or_used_watch_and_forbid_replay(self):
        with battle(SETUP) as w:
            execute(w, order=spec(max_actions=2))
            self.assertNotIn("reinforcement", w.session._client.get_state(reinforcement_probe=True))
            with self.assertRaises(BridgeCommandError) as caught:
                w.session._client.request("cast_ability", w.sent("cast_ability")[0])
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
        with battle(SETUP + "advance=function() if store.tick>335 then block_unit() end end") as w:
            report = execute(w)["standing_orders"]
            self.assertEqual(report["remaining_actions"]["reinforcements"], 1)
            self.assertNotIn("reinforcement", w.session._client.get_state(reinforcement_probe=True))
            result = w.session.execute(max_seconds=1, pause_on=SAFE)[0]
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertFalse(w.sent("cast_ability"))

    def test_owner_disconnect_retires_all_watches(self):
        setup = SETUP + HERO + """
store.player_gold=0
local closed={receive=function() return nil,"closed" end,close=function() end}
local owner={sock=closed,in_buf="",out_buf=""}
local process=bridge.process_line
bridge.process_line=function(line) return process(line,owner) end
after=function(cmd,p)
    if cmd=="set_paused" and p.pause_guard and p.pause_guard.initial then
        local t=bridge.tracker
        assert(t.reinforcements.owner==owner and t.retreat.owner==owner and t.queue_wait)
        local stale=bridge.dispatch_request({cmd=cmd,params=p},{})
        assert(not stale.ok and stale.error.code=="STALE_PAUSE")
        bridge.clients={{sock=closed,in_buf="",out_buf=""}}
        poll()
        assert(t.reinforcements and t.retreat and t.queue_wait)
        bridge.clients={owner}
        poll()
        assert(not t.reinforcements and not t.retreat and not t.queue_wait)
    end
end
advance=function() store.player_gold=300; h.health.hp=30; block_unit() end
"""
        with battle(setup) as w:
            report = execute(w, RETREAT, queue(BUILD), UNBLOCK)["standing_orders"]
            self.assertEqual((report["handoff"], report["remaining"]), ("max_run_seconds", [BUILD]))
            self.assertFalse(w.actions)

    def test_shared_action_resume_and_wall_limits(self):
        setup = SETUP + BLOCK + """
for i=1,16 do block(put("tower_archer_1","lock"..i)) end
for i=1,16 do put("tower_holder","lot"..i) end
advance=function() if c.tower.blocked then store.player_gold=2000; block_unit() end end
"""
        items = [dict(BUILD, holder_id=f"lot{i}") for i in range(1, 17)]
        with battle(setup) as w:
            report = execute(w, UNBLOCK, queue(*items), max_seconds=20)["standing_orders"]
            self.assertEqual((report["handoff"], len(report["executed"])), ("action_limit", MAX_ACTIONS))
            self.assertEqual((len(w.sent("cast_ability")), len(w.sent("click_entity")), report["remaining"]),
                             (1, 17, items[-2:]))
        with battle(SETUP + """
advance=function()
    local t=E:get_template("tower_archer_1").tower
    store.player_gold=t.price
    t.price=t.price+1
    block_unit()
end
""") as w:
            report = execute(w, queue(BUILD))["standing_orders"]
            self.assertEqual((report["handoff"], report["resumes"]), ("resume_limit", MAX_RESUMES))
            self.assertEqual(len(w.sent("cast_ability")), 1)
        with battle(SETUP) as w, patch("mcp_bridge.session.time.monotonic",
                                      side_effect=lambda: 2 if w.sent("cast_ability") else 0):
            with self.assertRaises(BridgeCommandError) as caught:
                execute(w, queue(BUILD), watchdog_override=1)
            self.assertEqual(caught.exception.code, "WATCHDOG_TIMEOUT")
            self.assertEqual([a["cmd"] for a in w.actions], ["cast_ability"])


    def test_same_intercept_target_leak_and_other_lane_take_priority(self):
        setup = SETUP + """
advance=function()
    if store.tick~=301 then return end
    e.nav_path.ni=P:get_end_node(1)-2
    e.pos=P.paths[1][1][e.nav_path.ni]
    local other=enemy(kind,70)
    other.nav_path.pi,other.nav_path.ni=2,P:get_end_node(2)-1
    other.pos=P.paths[2][1][other.nav_path.ni]
    other.vis.flags=bit.bor(other.vis.flags,F_FLYING)
end
"""
        with battle(setup, "kr2") as w:
            order = spec("kr2", condition="ground_intercept", node_min=210, node_max=214, radius=2000)
            result = execute(w, order=order)
            self.assertEqual(result["stop_reason"], "leak_danger")
            self.assertIn("reinforcements_ready", result["standing_orders"]["other_pause_reasons"])
            second = w.session.execute(max_seconds=1, pause_on=SAFE)[0]
            self.assertEqual(second["stop_reason"], "leak_danger")
            self.assertEqual({r["last_auto_pause"]["detail"]["path_index"] for r in (result, second)}, {1, 2})
            self.assertFalse(w.actions)

    def test_inherited_block_and_settlement_share_only_new_budget(self):
        setup = SETUP + BLOCK_SETUP + "advance=function(i) if i==177 then block(c) end end\n"
        for orders in ([UNBLOCK], [UNBLOCK, queue(BUILD)]):
            with self.subTest(orders=orders), battle(setup + during_settlement("block_unit()")) as w:
                initial = w.session.execute(max_seconds=6, pause_on=["tower_blocked"])[0]
                self.assertEqual(initial["battle"]["tick"], 540)
                w.calls.clear()
                result = execute(w, *orders, max_seconds=3)
                cast = result["standing_orders"]["executed"][1]
                self.assertEqual((cast["trigger_tick"], cast["tick"]), (541, 545))
                self.assertEqual(len(w.guards), 1)
                self.assertAlmostEqual(w.guards[0]["max_run_seconds"], 3 - (4 + len(orders)) / 60)
                self.assertIn(result["battle"]["tick"], (720, 721))

    def test_same_frame_guard_does_not_commit_leak_history(self):
        setup = SETUP + """
local tracks,alerts
before=function(cmd)
    if cmd=="cast_ability" then
        tracks,alerts=bridge.tracker.leak_tracks,bridge.tracker.leak_alert_tier
        assert(tracks[e.id].controlled)
    end
end
after=function(cmd)
    if cmd=="cast_ability" then
        assert(tracks==bridge.tracker.leak_tracks and alerts==bridge.tracker.leak_alert_tier)
    end
end
"""
        with battle(setup) as w:
            report = execute(w)["standing_orders"]
            self.assertEqual(report["executed"][0]["status"], "cast_confirmed")

    def test_expired_condition_in_click_burst_cannot_cast(self):
        setup = SETUP + BLOCK + during_settlement("""
if not e.was_blocked then block_unit() else e.enemy.blockers={} end
e.was_blocked=true
""")
        with battle(setup + "after=function() assert(#spawned==0) end") as w:
            with self.assertRaises(BridgeCommandError) as caught:
                execute(w, UNBLOCK, queue(BUILD), max_seconds=3)
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            self.assertEqual([a["cmd"] for a in w.actions if a["ok"]], ["click_entity"])
            self.assertEqual(len(w.guards), 1)
