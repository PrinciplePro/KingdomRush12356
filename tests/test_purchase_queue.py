"""P2 integration through the real client, shared Lua and installed game systems. No sockets or saves."""

import asyncio
import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from mcp.server.mcpserver.exceptions import ToolError

from mcp_bridge.server import create_server
from mcp_bridge.session import TacticalSession
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError
from tactics.executor import MAX_ACTIONS, MAX_RESUMES
from tactics.purchases import MAX_GOLD, MAX_QUEUE
from tests.support.luajit import ENEMY_ON_PATH, GAMES, SPRITE_FRAMES, native_exchange

BUILD = dict(cmd="build_tower", holder_id="01", template="tower_build_archer")
UPGRADE = dict(cmd="upgrade_tower", holder_id="01", template="tower_archer_2")
UNBLOCK = dict(type="tower_unblock")


def queue(*items, reserve_gold=0):
    return dict(type="purchase_queue", items=list(items), reserve_gold=reserve_gold)


# Real tower_upgrade system, construction and selected power/blocker coroutines.
# Only the clock, ECS insert/remove queues, GUI and scenario stimuli are driven here.
_ENGINE = """
local sys=require("systems").tower_upgrade
local scripts,removed,inserted={},{},{}
simulation.queue_remove_entity=function(self,e) table.insert(removed,e) end
simulation.queue_insert_entity=function(self,e) table.insert(inserted,e) end
local function flush()
    for _,e in ipairs(removed) do store.entities[e.id]=nil; scripts[e]=nil end
    for _,e in ipairs(inserted) do
        store.entities[e.id]=e
        if e.tower and e.tower.type=="build_animation" then scripts[e]=coroutine.create(e.main_script.update) end
    end
    removed,inserted={},{}
end
simulation.do_tick=function()
    tick()
    for e,co in pairs(scripts) do
        local ok,err=coroutine.resume(co,e,store)
        assert(ok,err)
        if coroutine.status(co)=="dead" then scripts[e]=nil end
    end
    sys:on_update(store.tick_length,store.tick_ts,store)
    flush()
end

local function put(name,h)
    local e=spawn(name)
    e.tower.holder_id=h
    return e
end
local a,b,c=put("tower_holder","01"),put("tower_holder","02"),put("tower_archer_1","03")
local storage=require("storage")
local function poll()
    bridge:update(store.tick_length)
    assert(not bridge.last_error,bridge.last_error)
end
local before,after,advance
"""

# Drive real systems.health rewards inside an existing settlement tick.
_REWARD = """
local function reward(amount)
    local e=spawn(({kr1="enemy_goblin",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME])
    e.health.hp,e.enemy.gold=0,amount
    store.damage_queue={}
    require("systems").health:on_update(store.tick_length,store.tick_ts,store)
    assert(e.health.dead)
    store.entities[e.id]=nil
    return e
end
"""

_WIRE = """
function exchange(line)
    local req=_REAL_JSON.decode(line)
    local cmd,p=req.cmd,req.params or {}
    if cmd=="get_state" and p.poll_epoch and not store.paused then
        for i=1,4000 do
            simulation.do_tick()
            if advance then advance(i) end
            poll()
            if store.paused or store.game_outcome or not gui.notiview.hidden then break end
        end
        assert(store.paused or store.game_outcome or not gui.notiview.hidden,"unbounded advance")
    end
    if before then before(cmd,p) end
    local reply=bridge.process_line(line)
    if after then after(cmd,p) end
    return reply
end
"""


class Wire:
    """In-memory socket. May corrupt one reply after Lua has actually handled the write."""

    def __init__(self, session, exchange):
        self.session = session
        self.exchange = exchange
        self.calls = []
        self.inject = lambda cmd, params, resp: None
        self.buffer = b""

    def sendall(self, wire):
        request = json.loads(wire)
        cmd, params = request["cmd"], request.get("params", {})
        self.calls.append((cmd, params))
        response = json.loads(self.exchange(wire.decode()))
        self.inject(cmd, params, response)
        self.buffer = (json.dumps(response) + "\n").encode()

    def recv(self, n):
        buf, self.buffer = self.buffer[:n], self.buffer[n:]
        return buf

    def close(self):
        self.buffer = b""

    def run(self, *items, reserve=0, both=False, **kw):
        orders = [queue(*items, reserve_gold=reserve)] + ([UNBLOCK] if both else [])
        kw.setdefault("max_seconds", 3)
        return self.session.execute(standing_orders=orders, **kw)[0]

    def sent(self, name):
        return [p for cmd, p in self.calls if cmd == name]

    @property
    def actions(self):
        return self.session._recorder.actions

    @property
    def guards(self):
        return [p["pause_guard"] for p in self.sent("set_paused") if "pause_guard" in p]


@contextmanager
def battle(setup="", gid="kr1"):
    with tempfile.TemporaryDirectory() as tmp, native_exchange(gid, _ENGINE + setup + _WIRE) as exchange:
        session = TacticalSession(data_dir=tmp, poll_interval=0)
        wire = Wire(session, exchange)
        session._client._sock = wire
        with patch.object(session._client, "connect", side_effect=AssertionError("offline only")):
            yield wire


class NativePurchases(unittest.TestCase):
    def test_build_native_completion_upgrade_and_remaining_time(self):
        for game in GAMES:
            with self.subTest(game=game), battle(gid=game) as w:
                result = w.run(dict(BUILD, template="tower_archer_1"), UPGRADE, reserve=120)
                report = result["standing_orders"]
                self.assertEqual(report["handoff"], "max_run_seconds", report)
                self.assertEqual(report["remaining"], [])
                self.assertEqual(report["resumes"], 2)
                self.assertEqual([x["cost"] for x in report["executed"]], [70, 110])
                self.assertEqual([x["holder_id"] for x in report["executed"]], ["01", "01"])
                self.assertEqual([e["type"] for e in result["new_events"]], ["build_complete"])
                completed = result["new_events"][0]
                self.assertEqual(completed["data"]["template_name"], "tower_archer_1")
                self.assertEqual(w.sent("upgrade_tower")[0]["tower_id"], completed["data"]["tower_id"])
                self.assertNotEqual(w.sent("upgrade_tower")[0]["tower_id"], report["executed"][0]["tower_id"])
                self.assertEqual([g["gold_threshold"] for g in w.guards], [190, 0, 0])
                self.assertEqual([g["borrow_build"] for g in w.guards], [False, True, False])
                self.assertEqual([g["build_complete"] for g in w.guards], [False, True, False])
                self.assertEqual([a["cmd"] for a in w.actions],
                                 ["build_tower", "set_paused", "upgrade_tower", "set_paused"])
                for row, trigger in zip(w.actions, ["gold_threshold"] * 2 + ["build_complete"] * 2):
                    self.assertEqual((row["source"], row["trigger_reason"]), ("standing_order", trigger))
                    self.assertEqual(row["tick"], row["receipt"]["tick"])
                    self.assertTrue(row["ok"])
                    if row["cmd"] == "set_paused":
                        self.assertAlmostEqual(row["params"]["max_run_seconds"], 13 - row["tick_ts"])
                self.assertEqual(w.actions[2]["trigger_tick"], completed["tick"])
                self.assertEqual(w.actions[2]["tick"], completed["tick"] + 1)
                self.assertTrue(all(p["allow_wave_peek"] is False for p in w.sent("get_state")))
                self.assertEqual(w.session.observe()[0]["new_events"], [])

    def test_paid_foundations_use_native_tw_unblock_then_build(self):
        for kind, price in (("jungle", 100), ("underground", 200)):
            with self.subTest(kind=kind), battle(f'put("tower_holder_blocked_{kind}","04")', "kr2") as w:
                unlock = dict(UPGRADE, holder_id="04", template="tower_holder")
                build = dict(BUILD, holder_id="04")
                self.assertEqual(w.run(build)["standing_orders"]["handoff"], "HOLDER_BLOCKED")
                self.assertFalse(w.sent("configure_auto_pause"))
                report = w.run(unlock, build)["standing_orders"]
                self.assertEqual([r["cost"] for r in report["executed"]], [price, 70])
                self.assertEqual(w.sent("upgrade_tower")[0]["pause_guard"]["head"]["action"], "tw_unblock")
                self.assertEqual(w.sent("build_tower")[0]["tower_id"], report["executed"][0]["tower_id"])
                self.assertEqual((report["remaining"], report["resumes"]), ([], 1))

    def test_two_real_power_ranks_cold_cards_and_event_cursor(self):
        for game, name, power in (("kr1", "tower_arcane_wizard", "teleport"),
                                  ("kr2", "tower_dwaarp", "drill"), ("kr3", "tower_arcane", "slumber")):
            setup = f"""
store.player_gold=2000
local t=put("{name}","04")
scripts[t]=coroutine.create(t.main_script.update)
local p=t.powers["{power}"]
after=function(cmd)
    if cmd=="buy_tower_power" then
        assert(not p.changed and p.level>0)
    end
end
"""
            with self.subTest(game=game), battle(setup, game) as w:
                intent = dict(cmd="buy_tower_power", holder_id="04", power=power)
                report = w.run(intent, intent)["standing_orders"]
                self.assertEqual([r["new_level"] for r in report["executed"]], [1, 2])
                self.assertEqual(report["remaining"], [])
                self.assertEqual(report["resumes"], 1)
                self.assertEqual([p["pause_guard"]["head"]["power_level"] for p in w.sent("buy_tower_power")], [0, 1])
                prices = {"kr1": [300, 100], "kr2": [400, 200], "kr3": [180, 180]}
                self.assertEqual([row["cost"] for row in w.actions[:2]], prices[game])
                self.assertGreater(w.actions[0]["first_cooldown_sec"], 0)
                self.assertEqual(w.actions[0]["first_cooldown_sec"], w.session._recorder._first_cooldowns[name, power])
                self.assertNotIn("first_cooldown_sec", w.actions[1])
                self.assertEqual([p["holder_id"] for p in w.sent("get_state")
                                  if p.get("tower_details") and p.get("cards_only")], ["04", "04"])
                self.assertEqual(w.actions[0]["trigger_tick"], w.actions[1]["trigger_tick"])
                first = next(i for i, (cmd, _) in enumerate(w.calls) if cmd == "set_paused")
                last = max(i for i, (cmd, _) in enumerate(w.calls) if cmd == "set_paused")
                self.assertNotIn("get_events", [cmd for cmd, _ in w.calls[first:last]])
                for i, (cmd, _) in enumerate(w.calls):
                    if cmd == "buy_tower_power":
                        self.assertTrue(w.calls[i - 1][1]["cards_only"])

    def test_explicit_completion_hands_back_and_next_call_has_no_queue(self):
        with battle() as w:
            result = w.run(BUILD, UPGRADE, pause_on=["build_complete"])
            report = result["standing_orders"]
            self.assertEqual(report["handoff"], "build_complete")
            self.assertEqual(report["remaining"], [UPGRADE])
            self.assertFalse(w.sent("upgrade_tower"))
            self.assertEqual(w.session._recorder.execute_configs[0]["pause_on"], ["build_complete"])
            self.assertTrue(all(g["build_complete"] and not g["borrow_build"] for g in w.guards))
            manual = w.session.execute(max_seconds=1, gold_trigger=150)[0]
            self.assertNotIn("standing_orders", manual)
            self.assertEqual(manual["stop_reason"], "gold_threshold")
            self.assertFalse(w.sent("upgrade_tower"))
            w.session.act([UPGRADE])
            self.assertNotIn("source", w.actions[-1])

    def test_unrelated_completion_is_delivered_without_touching_wrong_tower(self):
        setup = """
local other=put("tower_build_archer","04")
scripts[other]=coroutine.create(other.main_script.update)
for i=1,10 do simulation.do_tick();poll() end
"""
        with battle(setup) as w:
            result = w.run(BUILD, UPGRADE)
            events = [ev for ev in result["new_events"] if ev["type"] == "build_complete"]
            self.assertEqual([ev["data"]["holder_id"] for ev in events], ["04", "01"])
            self.assertEqual(w.sent("upgrade_tower")[0]["tower_id"], events[1]["data"]["tower_id"])
            self.assertEqual(result["standing_orders"]["resumes"], 2)


class Authorization(unittest.TestCase):
    def test_strict_queue_validation_before_io(self):
        bad_items = (None, [], {}, "auto", {"cmd": "sell_tower"}, {"cmd": "cast_ability"},
                     dict(BUILD, tower_id=1), dict(BUILD, power="foo"), dict(BUILD, template="a or b"),
                     dict(BUILD, holder_id=1), dict(BUILD, holder_id=""), dict(BUILD, template="*"),
                     dict(UPGRADE, template=None), dict(cmd="upgrade_tower", holder_id="01"),
                     dict(cmd="buy_tower_power", holder_id="01", power="x", template="x"),
                     dict(cmd="buy_tower_power", holder_id="01", power="a()"),
                     dict(BUILD, **{"if": "gold>100"}))
        q = queue(BUILD)
        amounts = (True, None, -1, "3", 3.0, MAX_GOLD + 1)
        bad = [[queue(item)] for item in bad_items]
        bad += [[queue(dict(BUILD, max_price=v))] for v in amounts]
        bad += [[queue(BUILD, reserve_gold=v)] for v in amounts]
        bad += [[queue()], [queue(*([BUILD] * (MAX_QUEUE + 1)))], [q, q], [q, UNBLOCK, q],
                [dict(q, repeat=True)], [dict(q, items=(BUILD,))], [dict(q, items={"a": BUILD})]]
        with battle() as w:
            for value in bad:
                with self.subTest(value=value), self.assertRaises(BridgeCommandError) as error:
                    w.session.execute(standing_orders=value)
                self.assertEqual(error.exception.code, "INVALID_PARAMS")
            for trigger in (0, 50):
                with self.assertRaises(BridgeCommandError) as error:
                    w.run(BUILD, gold_trigger=trigger)
                self.assertEqual(error.exception.code, "INVALID_PARAMS")
            with self.assertRaises(BridgeCommandError):
                w.run(BUILD, both=True, pause_on=[])
            self.assertEqual(w.calls, [])

    def test_real_mcp_binding_alone_combined_and_rejected(self):
        for orders in ([queue(BUILD)], [queue(BUILD), UNBLOCK], [UNBLOCK, queue(BUILD)]):
            with self.subTest(orders=orders), battle() as w:
                server, _ = create_server(session=w.session)
                self.assertEqual(sorted(t.name for t in asyncio.run(server.list_tools())),
                                 ["act", "execute", "inspect", "observe"])
                for bad in ([queue(dict(BUILD, max_price=True))], [queue(dict(BUILD, holder_id=1))],
                            [queue(dict(BUILD, cmd="sell_tower"))]):
                    with self.assertRaisesRegex(ToolError, "standing_orders"):
                        asyncio.run(server.call_tool("execute", {"standing_orders": bad}))
                duplicate = asyncio.run(server.call_tool("execute", {"standing_orders": [queue(BUILD)] * 2}))
                self.assertTrue(duplicate.is_error)
                self.assertIn("INVALID_PARAMS", duplicate.content[0].text)
                bad = asyncio.run(server.call_tool("execute", {"standing_orders": orders, "gold_trigger": 0}))
                self.assertTrue(bad.is_error)
                self.assertIn("INVALID_PARAMS", bad.content[0].text)
                self.assertFalse(w.calls)
                request = {"standing_orders": orders, "max_seconds": 2}
                if len(orders) == 1:
                    request["pause_on"] = []
                reply = asyncio.run(server.call_tool("execute", request))
                self.assertFalse(reply.is_error, reply.content)
                report = json.loads(reply.content[0].text)["standing_orders"]
                self.assertEqual(report["executed"][0]["holder_id"], "01")
                self.assertEqual(report["remaining"], [])

    def test_old_bridge_and_unsafe_initial_boards_cannot_be_armed(self):
        with battle() as w:
            w.inject = lambda c, p, r: r["data"].pop("guarded_purchases", None)
            with self.assertRaises(BridgeCommandError) as error:
                w.run(BUILD)
            self.assertEqual(error.exception.code, "GUARD_UNAVAILABLE")
            self.assertFalse(w.sent("configure_auto_pause"))
        for setup, reason in (("store.paused=false", "unsafe_pause"),
                              ("c.tower.blocked=true", "TOWER_BLOCKED"),
                              ('store.locked_towers={"tower_build_archer"}', "TOWER_LOCKED")):
            with self.subTest(setup=setup), battle(setup) as w:
                self.assertEqual(w.run(BUILD)["standing_orders"]["handoff"], reason)
                self.assertFalse(w.sent("configure_auto_pause") or w.guards)

    def test_wrong_slot_on_python_and_lua_sides(self):
        for value, code in (("1", "SLOT_1_PROTECTED"), ('"3"', "SLOT_3_REQUIRED"), ("nil", "NO_ACTIVE_SLOT")):
            for stage in ("initial", "purchase", "resume"):
                change = f"storage.active_slot_idx={value}"
                setup = {"initial": change,
                         "purchase": f'before=function(cmd) if cmd=="build_tower" then {change} end end',
                         "resume": f'after=function(cmd) if cmd=="build_tower" then {change} end end'}[stage]
                with self.subTest(stage=stage, slot=value), battle(setup) as w:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.run(BUILD)
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(len(w.guards), 0 if stage == "initial" else 1)
                    if stage == "purchase":
                        self.assertEqual(w.actions[-1]["error_code"], code)
                        self.assertEqual(w.actions[-1]["receipt"]["gold_after"], 300)

    def test_initial_configuration_and_release_require_fresh_board(self):
        for when, change in (('cmd=="configure_auto_pause"', 'bridge.tracker.other_pause_reasons={"leak_danger"}'),
                             ('cmd=="configure_auto_pause"', 'a.tower.holder_id="1"'),
                             ('cmd=="set_paused"', "tick()"),
                             ('cmd=="set_paused"', "gui.notiview.hidden=false")):
            setup = f"""
before=function(cmd,p) if {when} then {change} end end
after=function(cmd,p) if {when} then assert(store.paused and store.player_gold==300) end end
"""
            with self.subTest(when=when, change=change), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(BUILD)
                self.assertEqual(caught.exception.code, "STALE_PAUSE")
                self.assertFalse(w.sent("build_tower"))


class PurchaseSettlement(unittest.TestCase):
    def assert_unconfirmed(self, w, head=BUILD):
        tail = dict(BUILD, holder_id="02")
        with self.assertRaises(BridgeCommandError) as caught:
            w.run(head, tail)
        report = caught.exception.detail["standing_orders"]
        self.assertEqual((caught.exception.code, report["handoff"]), ("UNSETTLED", "UNSETTLED"))
        self.assertIs(report["head_unconfirmed"], True)
        self.assertEqual((report["executed"], report["resumes"], report["remaining"]), ([], 0, [head, tail]))
        self.assertEqual([(a["cmd"], a["error_code"]) for a in w.actions], [(head["cmd"], "UNSETTLED")])
        self.assertEqual(len(w.guards), 1)

    def test_two_tick_upgrade_with_reward_reproduces_both_kr1_receipts(self):
        # Delay just the ECS flush until tick two, as in the two L12 receipts.
        for balance in (175, 174):
            setup = _REWARD + f"""
store.player_gold={balance}
put("tower_archer_2","04").tower.spent=180
local step=simulation.do_tick
simulation.do_tick=function()
    if not store.paused then step(); return end
    tick()
    if #removed==0 then
        sys:on_update(store.tick_length,store.tick_ts,store)
    else
        flush()
        reward(4)
    end
end
"""
            with self.subTest(balance=balance), battle(setup) as w:
                item = dict(UPGRADE, holder_id="04", template="tower_archer_3")
                report = w.run(item)["standing_orders"]
                self.assertEqual((report["remaining"], report["resumes"]), ([], 1))
                row = report["executed"][0]
                self.assertEqual((row["cost"], row["gold_after"], row["gold_income"]), (160, balance - 156, 4))
                self.assertEqual((w.actions[0]["pulse_ticks"], w.actions[0]["receipt"]["gold_income"]), (2, 4))
                self.assertEqual(len(w.sent("upgrade_tower")), 1)

    def test_native_rewards_before_and_after_debit_across_purchase_types(self):
        for game, name, power, price in (("kr1", "tower_arcane_wizard", "teleport", 300),
                                         ("kr2", "tower_dwaarp", "drill", 400),
                                         ("kr3", "tower_arcane", "slumber", 180)):
            setup = _REWARD + f"""
store.player_gold=1000
c.tower.spent=70
local t=put("{name}","04")
scripts[t]=coroutine.create(t.main_script.update)
local step=simulation.do_tick
simulation.do_tick=function()
    if store.paused then reward(3) end
    step()
    if store.paused then reward(1) end
end
"""
            with self.subTest(game=game), battle(setup, game) as w:
                skill = dict(cmd="buy_tower_power", holder_id="04", power=power)
                report = w.run(BUILD, dict(UPGRADE, holder_id="03"), skill)["standing_orders"]
                self.assertEqual((report["remaining"], report["resumes"]), ([], 1))
                self.assertEqual([x["cost"] for x in report["executed"]], [70, 110, price])
                self.assertEqual([x["gold_after"] for x in report["executed"]], [934, 828, 832 - price])
                self.assertEqual([a["receipt"]["gold_income"] for a in w.actions[:3]], [4, 4, 4])
                self.assertNotIn("gold_income", w.actions[3]["receipt"])
                self.assertGreater(w.actions[2]["first_cooldown_sec"], 0)

    def test_paid_foundation_does_not_add_unblock_price_to_spent(self):
        setup = _REWARD + """
put("tower_holder_blocked_jungle","04")
store.player_gold=166
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused and store.player_gold==66 then reward(4) end
end
"""
        with battle(setup, "kr2") as w:
            unlock = dict(UPGRADE, holder_id="04", template="tower_holder")
            report = w.run(unlock, dict(BUILD, holder_id="04"))["standing_orders"]
            self.assertEqual([r["cost"] for r in report["executed"]], [100, 70])
            self.assertEqual([r["gold_after"] for r in report["executed"]], [70, 0])
            self.assertEqual(w.actions[0]["trigger_tick"], w.actions[1]["trigger_tick"])
            self.assertEqual(w.actions[0]["receipt"]["gold_income"], 4)
            self.assertNotIn("gold_income", w.actions[1]["receipt"])
            self.assertNotIn("gold_income", report["executed"][1])

    def test_reward_covering_purchase_still_interrupts_idle_gold(self):
        setup = _REWARD + """
local step=simulation.do_tick
simulation.do_tick=function() step(); if store.paused then reward(74) end end
"""
        with battle(setup) as w:
            action = w.run(BUILD)["standing_orders"]["executed"][0]
            self.assertEqual((action["gold_after"], action["cost"], action["gold_income"]), (304, 70, 74))
            recorder = BlackboxRecorder()
            for i in range(18):
                state = dict(wave_group_number=1, tick=i * 30, tick_ts=i, gold=300 if i <= 8 else 304)
                recorder.record_state(dict(battle=state, enemies=[dict(id=2, template_name="grunt")]))
                if i == 8:
                    recorder.record_action("build_tower", {}, ok=True, receipt=w.actions[0]["receipt"],
                                           result=action, trigger=dict(reason="gold_threshold", tick=240))
            self.assertNotIn("HIGH_GOLD_WINDOW", [d["kind"] for d in recorder.analyze()["diagnostics"]])

    def test_goal_income_reconciles_but_life_loss_still_vetoes_followup(self):
        setup = "level_paths(2)\n" + ENEMY_ON_PATH + """
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused then
        local name=({kr1="enemy_wolf_small",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME]
        local e=enemy(name,P:get_end_node(1))
        e.enemy.gold=4
        require("systems").goal_line:on_update(store.tick_length,store.tick_ts,store)
        store.entities[e.id]=nil
    end
end
"""
        for game in GAMES:
            with self.subTest(game=game), battle(setup, game) as w:
                tail = dict(BUILD, holder_id="02")
                result = w.run(BUILD, tail)
                report = result["standing_orders"]
                self.assertEqual((result["battle"]["lives"], result["battle"]["gold"]), (19, 234))
                self.assertEqual([e["type"] for e in result["new_events"]], ["enemy_leaked"])
                self.assertEqual(report["executed"][0]["gold_income"], 4)
                self.assertEqual(report["other_pause_reasons"], ["life_lost"])
                self.assertEqual((report["handoff"], report["resumes"], report["remaining"]),
                                 ("conflicting_pause", 0, [tail]))
                self.assertEqual(len(w.actions), 1)

    def test_missing_debit_or_extra_charge_masked_by_real_reward_never_passes(self):
        # Change the actual debit after the guard, before systems.lua charges
        # the replacement. A +4 overcharge and +4 bounty give an exact *net* match.
        for game, setup, item, price, change in (
            ("kr1", "", BUILD, 70, 'E:get_template("tower_archer_1").tower.price=actual'),
            ("kr3", "", dict(UPGRADE, holder_id="03"), 110, "new.tower.price=actual"),
            ("kr2", 'put("tower_holder_blocked_jungle","04")',
             dict(UPGRADE, holder_id="04", template="tower_holder"), 100, "old.tower_holder.unblock_price=actual"),
            ("kr1", 'put("tower_arcane_wizard","04")',
             dict(cmd="buy_tower_power", holder_id="04", power="teleport"), 300, "store.player_gold=500-actual"),
        ):
            signal = "tower-power-upgraded" if "power" in item else "tower-upgraded"
            for actual in (0, price + 4):
                scenario = _REWARD + setup + f"""
store.player_gold=500
local actual={actual}
require("hump.signal").register("{signal}",function(new,old) {change} end)
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused then reward(4) end
end
"""
                with self.subTest(item=item, actual=actual), battle(scenario, game) as w:
                    self.assert_unconfirmed(w, item)
                    self.assertEqual(w.actions[0]["gold_after"], 500 - actual + 4)

    def test_unexplained_wallet_changes_and_untrustworthy_signals_are_not_income(self):
        for change in (
            "store.player_gold=store.player_gold+4",
            "store.player_gold=store.player_gold-1",
            "reward(4); store.player_gold=store.player_gold+1",
            'local e=reward(4); store.entities[e.id]=e; store.player_gold=store.player_gold+4; '
            'require("hump.signal").emit("got-enemy-gold",e,4)',
            'require("hump.signal").emit("got-enemy-gold",c,0)',
        ):
            setup = _REWARD + f"""
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused then {change} end
end
"""
            with self.subTest(change=change), battle(setup) as w:
                self.assert_unconfirmed(w)
        # Even an exact final balance cannot replace the native debit signal.
        with battle('require("hump.signal").remove("tower-upgraded",bridge._signal_handlers["tower-upgraded"])') as w:
            self.assert_unconfirmed(w)

    def test_unexplained_changes_cannot_cancel_between_two_ticks(self):
        with battle("""
local step=simulation.do_tick
simulation.do_tick=function()
    if not store.paused then step(); return end
    tick()
    if #removed==0 then
        sys:on_update(store.tick_length,store.tick_ts,store)
        store.player_gold=store.player_gold-4
    else
        flush()
        store.player_gold=store.player_gold+4
    end
end
""") as w:
            self.assert_unconfirmed(w)
            self.assertEqual((w.actions[0]["gold_after"], w.actions[0]["pulse_ticks"]), (230, 2))

    def test_income_and_spent_checked_on_receipt_and_fresh_read(self):
        setup = _REWARD + """
local step=simulation.do_tick
simulation.do_tick=function() step(); if store.paused then reward(1) end end
"""
        for change in ("missing", "spent", "fresh", True, -1, 0, 1.0, "1", 2, None):
            with self.subTest(change=change), battle(setup) as w:
                def corrupt(cmd, params, reply):
                    if cmd == "build_tower":
                        data = reply["data"]
                        if change == "missing":
                            data["receipt"].pop("gold_income")
                        elif change == "spent":
                            data["tower"]["spent"] = 69
                        elif change != "fresh":
                            data["receipt"]["gold_income"] = change
                    if change == "fresh" and cmd == "get_state" and w.sent("build_tower"):
                        tower = next(t for t in reply["data"]["towers"] if t["holder_id"] == "01")
                        tower["spent"] = 0
                w.inject = corrupt
                self.assert_unconfirmed(w)

    def test_reward_fields_are_scoped_to_the_guarded_write(self):
        setup = _REWARD + """
local step=simulation.do_tick
simulation.do_tick=function() step(); if store.paused then reward(4) end end
"""
        with battle(setup) as w:
            w.run(BUILD)
            manual = w.session.act([dict(BUILD, holder_id="02")])
            self.assertTrue(manual["ok"])
            self.assertEqual(manual["results"][0]["data"]["cost"], 66)
            self.assertNotIn("source", w.actions[-1])
            self.assertNotIn("receipt", w.actions[-1])
            self.assertNotIn("gold_income", json.dumps(manual))


class QueueEconomy(unittest.TestCase):
    def test_same_threshold_already_funded_and_rearm_after_debit(self):
        for balance, resumes in ((300, 1), (159, 2)):
            setup = f"""
store.player_gold={balance}
advance=function(i)
    if store.player_gold<90 then store.player_gold=store.player_gold+1 end
end
after=function(cmd,p)
    if cmd=="configure_auto_pause" then
        bridge.auto_pause.gold_threshold=90
        bridge.tracker.gold_threshold_armed=false
    end
end
"""
            with self.subTest(balance=balance), battle(setup) as w:
                report = w.run(BUILD, dict(BUILD, holder_id="02"), reserve=20, pause_on=[])["standing_orders"]
                self.assertEqual(report["resumes"], resumes)
                self.assertEqual([g["gold_threshold"] for g in w.guards], [90] * resumes + [0])
                buys = [a for a in w.actions if a["cmd"] == "build_tower"]
                self.assertEqual(len(buys), 2)
                self.assertEqual(buys[0]["trigger_tick"] == buys[1]["trigger_tick"], resumes == 1)
                self.assertGreaterEqual(buys[-1]["gold_after"], 20)
                self.assertFalse(w.guards[-1]["build_complete"])

    def test_dynamic_raise_and_lower_and_cleared_threshold(self):
        setup = """
store.player_gold=70
advance=function(i)
    store.player_gold=store.player_gold+1
    if store.tick==301 then E:get_template("tower_archer_1").tower.price=80 end
end
"""
        with battle(setup) as w:
            result = w.run(BUILD, dict(UPGRADE, holder_id="03"), dict(BUILD, holder_id="02"), max_seconds=12)
            self.assertEqual([g["gold_threshold"] for g in w.guards], [70, 80, 110, 80, 0])
            self.assertEqual([r["cost"] for r in result["standing_orders"]["executed"]], [80, 110, 80])
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertEqual(w.actions[0]["cmd"], "set_paused")
            self.assertAlmostEqual(w.actions[0]["params"]["max_run_seconds"], 12 - 1 / 30)

    def test_zero_cost_quote_does_not_disable_internal_stop(self):
        with battle('E:get_template("tower_archer_1").tower.price=0;store.player_gold=0') as w:
            report = w.run(dict(BUILD, max_price=0))["standing_orders"]
            self.assertEqual(report["executed"][0]["cost"], 0)
            self.assertEqual((report["resumes"], report["handoff"]), (1, "max_run_seconds"))

    def test_reserve_and_fifo_no_substitution_or_skipping(self):
        expensive = dict(UPGRADE, holder_id="03")
        with battle("store.player_gold=120") as w:
            result = w.run(expensive, BUILD, reserve=11)
            report = result["standing_orders"]
            self.assertEqual((report["executed"], report["remaining"]), ([], [expensive, BUILD]))
            self.assertEqual(w.guards[0]["gold_threshold"], 121)
            self.assertFalse(w.actions)
        for item, reason in ((dict(BUILD, max_price=69), "price_limit"),
                             (dict(BUILD, holder_id="1"), "INVALID_TARGET"),
                             (dict(BUILD, template="absent"), "INVALID_BUILD_OPTION"),
                             (dict(UPGRADE, holder_id="03", template="absent"), "INVALID_UPGRADE")):
            with self.subTest(item=item), battle() as w:
                report = w.run(item, BUILD)["standing_orders"]
                self.assertEqual(report["handoff"], reason)
                self.assertEqual(report["remaining"], [item, BUILD])
                self.assertFalse(w.guards)

    def test_reprice_or_replacement_during_wait_is_not_a_blank_cheque(self):
        for change, reason in (('E:get_template("tower_archer_1").tower.price=100', "price_limit"),
                               ('store.entities[a.id]=nil;put("tower_holder","01")', "stale_target"),
                               ('store.locked_towers={"tower_build_archer"}', "TOWER_LOCKED")):
            with self.subTest(change=change), battle(f"advance=function() {change} end") as w:
                report = w.run(dict(BUILD, max_price=80))["standing_orders"]
                self.assertEqual(report["handoff"], reason)
                self.assertEqual((report["executed"], report["resumes"]), ([], 0))

    def test_start_during_construction_uses_no_guessed_price(self):
        setup = """
local t=put("tower_build_archer","04")
scripts[t]=coroutine.create(t.main_script.update)
"""
        with battle(setup) as w:
            report = w.run(dict(UPGRADE, holder_id="04"))["standing_orders"]
            self.assertTrue(w.guards[0]["borrow_build"])
            self.assertNotIn("price", w.guards[0]["head"])
            self.assertEqual(w.actions[0]["trigger_reason"], "build_complete")
            self.assertEqual((report["resumes"], report["remaining"]), (1, []))
        with battle(setup + 'advance=function() if store.entities[t.id] then t.build_name="tower_mage_1" end end') as w:
            self.assertEqual(w.run(dict(UPGRADE, holder_id="04"))["standing_orders"]["handoff"], "stale_target")
            self.assertFalse(w.actions)

    def test_simulation_deadline_counts_settlement_and_stops_before_next_order(self):
        with battle() as w:
            second = dict(BUILD, holder_id="02")
            report = w.run(BUILD, second, max_seconds=.11)["standing_orders"]
            self.assertEqual((report["handoff"], report["remaining"]), ("simulation_budget", [second]))
            self.assertEqual(len(w.sent("build_tower")), 1)
            self.assertEqual(report["resumes"], 0)

    def test_internal_and_explicit_completion_with_simultaneous_gold(self):
        # Only an explicit listener may be active alongside a funded quote.
        setup = """
local other=put("tower_build_archer","04")
scripts[other]=coroutine.create(other.main_script.update)
store.player_gold=69
advance=function()
    if not store.entities[other.id] then store.player_gold=70 end
end
"""
        with battle(setup) as w:
            report = w.run(BUILD, pause_on=["build_complete"])["standing_orders"]
            self.assertEqual((report["handoff"], report["other_pause_reasons"]), ("conflicting_pause", ["gold_threshold"]))
            self.assertEqual((report["executed"], report["resumes"]), ([], 0))
            self.assertFalse(w.actions)


_BLOCK_SETUP = SPRITE_FRAMES + """
store.tick_length=1/60
local function block(t)
    local m=spawn("mod_veznan_tower")
    m.pos=t.pos
    m.modifier.target_id,m.modifier.ts=t.id,store.tick_ts
    local co=coroutine.create(m.main_script.update)
    scripts[m]=co
    local ok,err=coroutine.resume(co,m,store)
    assert(ok,err)
end

local orig=simulation.do_tick
simulation.do_tick=function() orig(); for e in pairs(scripts) do if e.modifier then frames(e) end end end
"""

_BLOCK = _BLOCK_SETUP + """
block(c)
store.player_gold=0
advance=function()
    if c.tower.blocked then store.player_gold=300 end
end

"""

_LEAK = "level_paths(2)\n" + ENEMY_ON_PATH + """
local function leak()
    enemy("enemy_wolf_small",P:get_end_node(1)-3)
end
"""


class CombinedOrders(unittest.TestCase):
    def test_take_block_starts_a_new_budget_but_charges_every_settlement_tick(self):
        # The native blocker takes 63 frames to bind. The old run lasts 4s at 60 Hz.
        setup = _BLOCK_SETUP + "advance=function(i) if i==177 then block(c) end end"
        with battle(setup) as w:
            initial = w.session.execute(max_seconds=6, pause_on=["tower_blocked"])[0]
            start = initial["battle"]["tick"]
            self.assertEqual((initial["stop_reason"], start), ("tower_blocked", 540))
            w.calls.clear()
            result = w.run(BUILD, both=True, max_seconds=3)
            report = result["standing_orders"]
            self.assertEqual((report["handoff"], report["remaining"], report["resumes"]), ("max_run_seconds", [], 1))
            self.assertEqual([a["cmd"] for a in w.actions], ["click_entity", "build_tower", "set_paused"])
            self.assertEqual([a["tick"] - start for a in w.actions], [5, 6, 6])
            self.assertEqual(len(w.guards), 1)
            self.assertAlmostEqual(w.guards[0]["max_run_seconds"], 3 - 6 / 60)
            self.assertIn(result["battle"]["tick"] - start, (180, 181))

    def test_existing_block_can_only_be_taken_at_its_original_isolated_tick(self):
        for change, reason in (("", "max_run_seconds"), ("tick()", "stale_pause"),
                               ('bridge.tracker.other_pause_reasons={"leak_danger"}', "conflicting_pause")):
            setup = _BLOCK + f"""
local seen
before=function(cmd,p)
    if cmd=="get_state" and p.purchase_probe and not seen then
        seen=true
        {change}
    end
end
"""
            with self.subTest(change=change), battle(setup) as w:
                initial = w.session.execute(max_seconds=3, pause_on=["tower_blocked"])[0]
                self.assertEqual(initial["stop_reason"], "tower_blocked")
                tick = initial["new_events"][-1]["tick"]
                w.calls.clear()
                report = w.run(BUILD, both=True)["standing_orders"]
                self.assertEqual(report["handoff"], reason)
                if change:
                    self.assertFalse(w.guards or w.actions)
                else:
                    self.assertEqual([a["cmd"] for a in w.actions], ["click_entity", "build_tower", "set_paused"])
                    self.assertEqual(w.actions[0]["trigger_tick"], tick)
                    self.assertEqual(w.guards[0]["pause_tick"], tick)
                    self.assertAlmostEqual(w.guards[0]["max_run_seconds"], 3 - 6 / 60)

    def test_native_dual_stop_click_then_purchase_or_handoff_while_releasing(self):
        for item in (BUILD, dict(UPGRADE, holder_id="03")):
            with self.subTest(item=item), battle(_BLOCK) as w:
                report = w.run(item, both=True)["standing_orders"]
                self.assertEqual(report["type"], "combined")
                self.assertEqual(report["executed"][0]["status"], "releasing")
                self.assertEqual(w.actions[0]["trigger_reason"], "tower_blocked")
                self.assertEqual(w.actions[0]["other_pause_reasons"], ["gold_threshold"])
                if item == BUILD:
                    self.assertEqual([a["cmd"] for a in w.actions], ["click_entity", "build_tower", "set_paused"])
                    self.assertEqual(w.actions[0]["trigger_tick"], w.actions[1]["trigger_tick"])
                    self.assertEqual(report["remaining"], [])
                else:
                    self.assertEqual((report["handoff"], report["remaining"]), ("TOWER_BLOCKED", [item]))
                    self.assertEqual([a["cmd"] for a in w.actions], ["click_entity"])
        with battle(_BLOCK) as w:
            self.assertEqual(w.run(BUILD)["standing_orders"]["handoff"], "conflicting_pause")
            self.assertFalse(w.actions)

    def test_queue_exhaustion_leaves_p1_armed(self):
        with battle(_BLOCK + "store.player_gold=300;advance=nil") as w:
            report = w.run(BUILD, both=True)["standing_orders"]
            self.assertEqual([a["cmd"] for a in report["executed"]], ["build_tower", "click_entity"])
            self.assertEqual(report["resumes"], 2)
            self.assertEqual([g["gold_threshold"] for g in w.guards], [70, 0, 0])

    def test_native_leak_at_gold_stop_and_during_settlement(self):
        with battle(_LEAK + "advance=leak") as w:
            result = w.run(BUILD, pause_on=["leak_danger"])
            self.assertEqual(result["stop_reason"], "leak_danger")
            self.assertEqual(result["standing_orders"]["other_pause_reasons"], ["gold_threshold"])
            self.assertFalse(w.actions)
        with battle(_LEAK + """
local original=simulation.do_tick
simulation.do_tick=function() original(); if store.paused then leak() end end
""") as w:
            report = w.run(BUILD, dict(BUILD, holder_id="02"), pause_on=["leak_danger"])["standing_orders"]
            self.assertEqual(report["other_pause_reasons"], ["leak_danger"])
            self.assertEqual((report["handoff"], report["resumes"]), ("conflicting_pause", 0))
            self.assertEqual(len(report["executed"]), 1)
            self.assertEqual([a["cmd"] for a in w.actions], ["build_tower"])

    def test_primary_secondary_swaps_and_triple_hits_veto_entire_stop(self):
        for conflict in ("leak_danger", "life_lost", "tower_destroyed", "hero_died", "new_enemy_type",
                         "path_activated", "next_wave_ready", "wave_start", "other_unknown", "build_complete"):
            for first in (True, False):
                primary = conflict if first else "gold_threshold"
                other = "gold_threshold" if first else conflict
                setup = _BLOCK + f"""
before=function(cmd,p)
    if cmd=="get_state" and p.poll_epoch then
        bridge.tracker.last_auto_pause.reason="{primary}"
        bridge.tracker.other_pause_reasons={{"tower_blocked","{other}"}}
    end
end
"""
                with self.subTest(primary=primary, other=other), battle(setup) as w:
                    report = w.run(BUILD, both=True)["standing_orders"]
                    self.assertEqual(report["handoff"], "conflicting_pause")
                    self.assertEqual(report["other_pause_reasons"], ["tower_blocked", other])
                    self.assertEqual((len(w.guards), report["resumes"]), (1, 0))
                    self.assertFalse(w.actions)

    def test_resume_cap_across_empty_requotes(self):
        setup = """
advance=function()
    local t=E:get_template("tower_archer_1").tower
    store.player_gold=t.price
    t.price=t.price+1
end
"""
        with battle(setup) as w:
            report = w.run(BUILD)["standing_orders"]
            self.assertEqual((report["handoff"], report["resumes"]), ("resume_limit", MAX_RESUMES))
            self.assertEqual([a["cmd"] for a in w.actions], ["set_paused"] * MAX_RESUMES)

    def test_global_limit_across_both_types(self):
        setup = _BLOCK + """
for i=1,16 do block(put("tower_archer_1","lock"..i)) end
for i=1,16 do put("tower_holder","lot"..i) end
advance=function() if c.tower.blocked then store.player_gold=2000 end end
"""
        items = [dict(BUILD, holder_id=f"lot{i}") for i in range(1, 17)]
        with battle(setup) as w:
            report = w.run(*items, both=True, max_seconds=20)["standing_orders"]
            self.assertEqual(report["handoff"], "action_limit", report)
            self.assertEqual(len(report["executed"]), MAX_ACTIONS)
            self.assertEqual((report["resumes"], report["remaining"]), (0, items[-1:]))
            self.assertEqual(len(w.sent("click_entity")), 17)
            self.assertEqual(len(w.sent("build_tower")), 15)


class FailClosed(unittest.TestCase):
    def test_native_errors_fail_once_with_original_receipt(self):
        for item, change, code in (
            (BUILD, "store.player_gold=75", "INSUFFICIENT_GOLD"),
            (BUILD, 'store.locked_towers={"tower_build_archer"}', "TOWER_LOCKED"),
            (UPGRADE, 'store.locked_towers={"tower_archer_2"}', "UPGRADE_LOCKED"),
            (UPGRADE, "c.tower.blocked=true", "TOWER_BLOCKED"),
            (UPGRADE, "store.entities[c.id]=nil", "INVALID_TARGET"),
        ):
            if item == UPGRADE:
                item = dict(item, holder_id="03")
            setup = f'before=function(cmd,p) if cmd=="{item["cmd"]}" then {change} end end'
            with self.subTest(code=code), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(item, BUILD, reserve=10)
                exc = caught.exception
                self.assertEqual(exc.code, code)
                self.assertEqual(exc.detail["standing_orders"]["remaining"], [item, BUILD])
                self.assertEqual(exc.detail["standing_orders"]["handoff"], code)
                self.assertEqual(len(w.actions), 1)
                self.assertEqual(w.actions[0]["receipt"], exc.detail["receipt"])
                self.assertEqual(w.actions[0]["error_code"], code)
                self.assertEqual(w.actions[0]["source"], "standing_order")
                self.assertEqual(len(w.guards), 1)
                self.assertIsNone(w.session._running_config)

    def test_destroy_event_differs_from_command_failure(self):
        with battle("""
advance=function()
    c.tower.destroy=true
    require("hump.signal").emit("tower-removed",c)
end
""") as w:
            result = w.run(BUILD)
            self.assertEqual(result["stop_reason"], "tower_destroyed")
            self.assertEqual(result["new_events"][0]["type"], "tower_destroyed")
            self.assertFalse(w.actions)
        with battle() as w:
            def fail(cmd, params, resp):
                if cmd == "build_tower":
                    resp.update(ok=False, error=dict(code="TOWER_DESTROYED", message="native error",
                                                    detail=dict(receipt=resp["data"]["receipt"])))
            w.inject = fail
            with self.assertRaises(BridgeCommandError) as caught:
                w.run(BUILD)
            self.assertEqual(caught.exception.code, "TOWER_DESTROYED")
            self.assertEqual(w.actions[0]["error_code"], "TOWER_DESTROYED")
            self.assertEqual(len(w.actions), 1)

    def test_actual_lua_guard_race_prevents_purchase_and_resume(self):
        for change in ('bridge.tracker.other_pause_reasons={"leak_danger"}',
                       'bridge.tracker.last_auto_pause.reason="life_lost"',
                       "bridge.tracker.last_auto_pause.tick=0", "store.tick=store.tick+1",
                       "bridge.event_log.next_seq=bridge.event_log.next_seq+1", "store.level_idx=2",
                       "store.paused=false", "store.lives=19", "gui.notiview.hidden=false"):
            for boundary in ("purchase", "resume"):
                when = 'cmd=="build_tower"' if boundary == "purchase" else 'cmd=="set_paused" and not p.pause_guard.initial'
                setup = f"""
local original
before=function(cmd,p)
    if {when} then
        original=bridge.auto_pause.max_run_seconds
        {change}
    end
end
after=function(cmd,p)
    if {when} then
        assert(bridge.auto_pause.max_run_seconds==original)
        assert(bridge.auto_pause.gold_threshold==0 and not bridge.auto_pause.build_complete)
        assert(bridge.tracker.last_auto_pause)
        assert(store.player_gold=={300 if boundary == "purchase" else 230})
    end
end
"""
                with self.subTest(change=change, boundary=boundary), battle(setup) as w:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.run(BUILD, UPGRADE)
                    self.assertEqual(caught.exception.code, "STALE_PAUSE")
                    report = caught.exception.detail["standing_orders"]
                    self.assertEqual((len(report["executed"]), report["resumes"]), (int(boundary == "resume"), 0))
                    self.assertEqual(w.actions[-1]["error_code"], "STALE_PAUSE")

    def test_lua_rechecks_entity_price_rank_and_borrowed_construction(self):
        for item, change in (
            (BUILD, 'a.tower.holder_id="1"'),
            (BUILD, 'E:get_template("tower_archer_1").tower.price=60'),
            (BUILD, 'a.tower.upgrade_to="tower_build_mage"'),
            (dict(cmd="buy_tower_power", power="teleport", holder_id="04"), "t.powers.teleport.level=1"),
        ):
            setup = f"""
store.player_gold=500
local t=put("tower_arcane_wizard","04")
before=function(cmd,p) if cmd=="{item["cmd"]}" then {change} end end
after=function(cmd,p) if cmd=="{item["cmd"]}" then assert(store.player_gold==500) end end
"""
            with self.subTest(change=change), battle(setup) as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(item)
                self.assertEqual(caught.exception.code, "STALE_PAUSE")
                self.assertEqual(len(w.actions), 1)
        with battle("""
before=function(cmd,p)
    if cmd=="set_paused" and not p.pause_guard.initial then
        store.entities[p.pause_guard.head.id].build_name="tower_mage_1"
    end
end
""") as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.run(BUILD, UPGRADE)
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            self.assertFalse(w.sent("upgrade_tower"))

    def test_click_veto_between_python_and_lua(self):
        with battle(_BLOCK + """
before=function(cmd)
    if cmd=="click_entity" then bridge.tracker.other_pause_reasons={"gold_threshold","leak_danger"} end
end
""") as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.run(BUILD, both=True)
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            self.assertEqual(len(w.actions), 1)
            self.assertEqual(w.actions[0]["trigger_tick"], w.actions[0]["receipt"]["tick"])
            self.assertFalse(w.sent("build_tower"))

    def test_unconfirmed_receipt_or_fresh_state_never_dequeues(self):
        for mutate in (lambda d: d.update(settled=False), lambda d: d.pop("settled"), lambda d: d.update(settled=1),
                       lambda d: d.update(cost=71), lambda d: d.update(gold=999), lambda d: d.update(template="other"),
                       lambda d: d["receipt"].update(gold_before=1), lambda d: d["receipt"].update(gold_after=1),
                       lambda d: d["receipt"].update(gold_before="300"), lambda d: d.pop("target_template"),
                       lambda d: d["receipt"].update(tick_ts=20), lambda d: d.update(pulse_ticks=3),
                       lambda d: d["tower"].update(holder_id="1"), lambda d: d["tower"].update(build_name="other"),
                       lambda d: d["tower"].update(id=1), lambda d: d["receipt"].pop("event_seq")):
            with self.subTest(mutate=mutate), battle() as w:
                w.inject = lambda c, p, r: mutate(r["data"]) if c == "build_tower" else None
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(BUILD, UPGRADE)
                report = caught.exception.detail["standing_orders"]
                self.assertEqual((report["handoff"], report["head_unconfirmed"]), ("UNSETTLED", True))
                self.assertEqual((report["executed"], report["remaining"]), ([], [BUILD, UPGRADE]))
                self.assertEqual([a["error_code"] for a in w.actions], ["UNSETTLED"])
                self.assertEqual(w.actions[0]["expected_cost"], 70)
        for change in ("store.player_gold=10", 'for _,e in pairs(store.entities) do e.build_name="wrong" end'):
            with self.subTest(change=change), battle(f'after=function(cmd) if cmd=="build_tower" then {change} end end') as w:
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(BUILD, UPGRADE)
                self.assertEqual(caught.exception.code, "UNSETTLED")
                self.assertEqual(len(w.actions), 1)

    def test_false_power_rank_or_cold_card_race(self):
        intent = dict(cmd="buy_tower_power", holder_id="04", power="teleport")
        for stage in ("cold", "reply", "fresh"):
            with self.subTest(stage=stage), battle('put("tower_arcane_wizard","04");store.player_gold=1000') as w:
                def inject(cmd, params, reply):
                    if cmd == "buy_tower_power" and stage == "reply":
                        reply["data"]["new_level"] = 2
                    if cmd == "get_state" and ((stage == "cold" and params.get("cards_only"))
                                               or (stage == "fresh" and w.sent("buy_tower_power"))):
                        t = next(t for t in reply["data"]["towers"] if t["holder_id"] == "04")
                        for option in t["power_options"]:
                            option["level"] = 2
                w.inject = inject
                if stage == "cold":
                    self.assertEqual(w.run(intent)["standing_orders"]["handoff"], "stale_target")
                    self.assertFalse(w.actions)
                else:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.run(intent, intent)
                    self.assertEqual(caught.exception.code, "UNSETTLED")
                    self.assertEqual(len(w.actions), 1)

    def test_lost_reply_preserves_prior_item_and_never_retries(self):
        second = dict(BUILD, holder_id="02")
        for loss in ("missing", "disconnect", "malformed"):
            with self.subTest(loss=loss), battle() as w:
                def inject(cmd, params, reply):
                    if cmd == "build_tower" and params["holder_id"] == "02":
                        if loss == "disconnect":
                            raise OSError("write succeeded but reply lost")
                        if loss == "malformed":
                            reply["id"] = -1
                        else:
                            reply["data"].pop("receipt")
                w.inject = inject
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(BUILD, second, UPGRADE)
                report = caught.exception.detail["standing_orders"]
                self.assertEqual(caught.exception.code, "RECEIPT_UNAVAILABLE")
                self.assertEqual((len(report["executed"]), report["remaining"]), (1, [second, UPGRADE]))
                self.assertTrue(report["head_unconfirmed"])
                self.assertEqual((len(w.sent("build_tower")), len(w.guards)), (2, 1))
                self.assertEqual(w.actions[-1]["settlement"], "unknown")
                self.assertEqual(w.actions[-1]["error_code"], "RECEIPT_UNAVAILABLE")
                self.assertIsNone(w.session._running_config)

    def test_disconnect_after_valid_receipt_cannot_confirm_or_resume(self):
        with battle() as w:
            def drop(cmd, params, reply):
                if cmd == "get_state" and w.sent("build_tower"):
                    raise OSError("lost confirm read")
            w.inject = drop
            with self.assertRaises(BridgeCommandError) as caught:
                w.run(BUILD, UPGRADE)
            self.assertEqual(caught.exception.code, "CONNECTION_LOST")
            report = caught.exception.detail["standing_orders"]
            self.assertTrue(report["head_unconfirmed"])
            self.assertEqual((report["executed"], report["remaining"]), ([], [BUILD, UPGRADE]))
            self.assertEqual((len(w.guards), len(w.sent("build_tower"))), (1, 1))
            self.assertEqual(w.actions[0]["receipt"]["gold_after"], 230)
            self.assertEqual(w.actions[0]["error_code"], "UNSETTLED")

    def test_switch_restart_outcome_popup_and_hidden_gui_end_authority(self):
        for change, reason in (("store.level_idx=2", "battle_changed"), ("bridge:game_init()", "battle_changed"),
                               ("gui.notiview.hidden=false", "notification_open"),
                               ("gui.manual_gui_hide=true", "unsafe_pause"),
                               ("store.game_outcome={victory=false}", "game_outcome"),
                               ("director.active_item=nil", "left_battle")):
            with self.subTest(change=change), battle(f'after=function(cmd) if cmd=="build_tower" then {change} end end') as w:
                result = w.run(BUILD, dict(BUILD, holder_id="02"))
                self.assertEqual(result["standing_orders"]["handoff"], reason)
                self.assertEqual((len(w.sent("build_tower")), len(w.guards)), (1, 1))
                self.assertIsNone(w.session._running_config)

    def test_one_watchdog_includes_cold_read_and_native_work(self):
        clock = 0.0
        def delay(cmd, params, reply):
            nonlocal clock
            if cmd == "build_tower" or params.get("cards_only"):
                clock += .6
        with battle('put("tower_arcane_wizard","04");store.player_gold=1000') as w:
            w.inject = delay
            item = dict(cmd="buy_tower_power", holder_id="04", power="teleport")
            with patch("mcp_bridge.session.time.monotonic", side_effect=lambda: clock):
                with self.assertRaises(BridgeCommandError) as caught:
                    w.run(BUILD, UPGRADE, item, watchdog_override=1)
            self.assertEqual(caught.exception.code, "WATCHDOG_TIMEOUT")
            self.assertEqual(caught.exception.detail["standing_orders"]["remaining"], [item])
            self.assertEqual(len(w.guards), 2)
            self.assertFalse(w.sent("buy_tower_power"))
