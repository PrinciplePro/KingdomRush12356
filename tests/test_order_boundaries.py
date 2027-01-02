"""Call boundaries and the evidence left by a paused settlement."""

import json
import unittest
from unittest.mock import patch

from tactics.bridge_client import BridgeCommandError
from tactics.executor import Executor
from tests.support.luajit import GAMES
from tests.support.orders import BLOCK, BLOCK_SETUP, BUILD, UNBLOCK, battle, queue
from tests.support.reinforcements import HERO, RETREAT, SAFE, SETUP, spec


class LegacyAdvance(unittest.TestCase):
    def test_omitted_null_and_empty_identical_wire_events_and_saved_blackbox(self):
        def transcript(game, **options):
            with battle("advance=function() store.lives=19 end", game) as w, \
                    patch("mcp_bridge.session.time.monotonic", return_value=0):
                requests = []
                send = w.sendall

                def capture(data):
                    requests.append(data)
                    send(data)

                w.sendall = capture
                result = w.session.execute(max_seconds=1, **options)[0]
                view = w.session.observe()[0]
                self.assertEqual([e["type"] for e in result["new_events"]], ["enemy_leaked"])
                self.assertEqual(view["new_events"], [])
                self.assertNotIn("standing_orders", result)
                self.assertFalse(w.guards)
                self.assertNotIn(b"_probe", b"".join(requests))
                self.assertNotIn(b'"allow_wave_peek":true', b"".join(requests))
                w.session._recorder.started_at = "20270101T000000Z"
                blackbox = w.session._recorder.save().read_bytes()
                self.assertNotIn(b"pause_tick", blackbox)
                return b"".join(requests), json.dumps([result, view]).encode(), blackbox

        for game in GAMES:
            with self.subTest(game=game):
                legacy = transcript(game)
                self.assertEqual(legacy, transcript(game, standing_orders=None))
                self.assertEqual(legacy, transcript(game, standing_orders=[]))


class UnblockEntry(unittest.TestCase):
    def test_watchdog_covers_configuration_before_initial_release(self):
        for orders in ([UNBLOCK], [queue(BUILD)], [spec()], [RETREAT]):
            with self.subTest(order=orders[0]["type"]), battle(SETUP + HERO) as w, \
                    patch("mcp_bridge.session.time.monotonic",
                          side_effect=lambda: 2 if w.sent("configure_auto_pause") else 0):
                with self.assertRaises(BridgeCommandError) as caught:
                    w.session.execute(max_seconds=1, standing_orders=orders, watchdog_override=1)
                self.assertEqual(caught.exception.code, "WATCHDOG_TIMEOUT")
                self.assertFalse(w.sent("set_paused"))
                self.assertFalse(w.actions)
                self.assertIsNone(w.session._client._sock)

    def test_fresh_danger_before_initial_release_does_not_consume_the_alert(self):
        for orders in ([UNBLOCK], [queue(BUILD)], [spec()], [RETREAT]):
            for change, reason in (("enemy(kind,P:get_end_node(1)-2)", "leak_danger"),
                                   ("c.tower.blocked=true", "tower_blocked")):
                setup = SETUP + f"""
before=function(cmd,p)
    if cmd=="set_paused" then {change} end
end
after=function(cmd)
    if cmd=="set_paused" then
        assert(store.paused and store.tick==300 and not next(bridge.tracker.leak_tracks))
        assert(not bridge.tracker.queue_wait and not bridge.tracker.reinforcements and not bridge.tracker.retreat)
    end
end
"""
                with self.subTest(order=orders[0]["type"], reason=reason), battle(setup + HERO) as w:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.session.execute(max_seconds=1, pause_on=SAFE, standing_orders=orders)
                    self.assertEqual(caught.exception.code, "STALE_PAUSE")
                    self.assertIn(reason, caught.exception.detail["standing_orders"]["other_pause_reasons"])
                    self.assertFalse(w.actions)

    def test_initial_state_changes_before_configuration_or_unpause(self):
        for boundary in ("configure_auto_pause", "set_paused"):
            for change in ("store.lives=19", "store.paused=false", "gui.manual_gui_hide=true", "tick()",
                           "bridge.event_log.next_seq=bridge.event_log.next_seq+1", "store.restart_count=2",
                           'bridge.tracker.other_pause_reasons={"leak_danger"}'):
                setup = f'before=function(cmd) if cmd=="{boundary}" then {change} end end'
                with self.subTest(boundary=boundary, change=change), battle(setup) as w:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.session.execute(max_seconds=1, standing_orders=[UNBLOCK])
                    self.assertEqual(caught.exception.code, "STALE_PAUSE")
                    self.assertFalse(w.sent("click_entity"))
                    self.assertFalse(any(p.get("poll_epoch") for p in w.sent("get_state")))

    def test_only_current_isolated_block_is_taken_without_an_unpause(self):
        for change, reason in (("", "max_run_seconds"), ("tick()", "stale_pause"),
                               ('bridge.tracker.other_pause_reasons={"leak_danger"}', "conflicting_pause")):
            setup = BLOCK_SETUP + f"""
advance=function(i) if i==177 then block(c) end end
local first=true
before=function(cmd,p)
    if cmd=="get_state" and not p.poll_epoch then
        if first then first=false else before=nil; {change} end
    end
end
"""
            with self.subTest(change=change), battle(setup) as w:
                first = w.session.execute(max_seconds=6, pause_on=["tower_blocked"])[0]
                self.assertEqual(first["battle"]["tick"], 540)
                w.calls.clear()
                result = w.session.execute(max_seconds=3, standing_orders=[UNBLOCK])[0]
                self.assertEqual(result["standing_orders"]["handoff"], reason)
                if change:
                    self.assertFalse(w.actions or w.guards)
                else:
                    self.assertEqual([a["cmd"] for a in w.actions], ["click_entity", "set_paused"])
                    self.assertEqual(w.actions[0]["trigger_tick"], 540)
                    self.assertEqual(w.actions[0]["tick"], 545)
                    self.assertEqual(len(w.guards), 1)
                    self.assertAlmostEqual(w.guards[0]["max_run_seconds"], 3 - 5/60)
                    self.assertIn(result["battle"]["tick"], (720, 721))

    def test_watchdog_expires_in_next_step_before_click_or_resume(self):
        original = Executor.next_step
        for late in ("click_entity", "set_paused"):
            now = 0

            def delayed(*args):
                nonlocal now
                step = original(*args)
                if step and step[0] == late:
                    now += 2
                return step

            with self.subTest(late=late), battle(BLOCK) as w, patch.object(Executor, "next_step", delayed), \
                    patch("mcp_bridge.session.time.monotonic", side_effect=lambda: now):
                with self.assertRaises(BridgeCommandError) as caught:
                    w.session.execute(max_seconds=3, watchdog_override=1, standing_orders=[UNBLOCK])
                self.assertEqual(caught.exception.code, "WATCHDOG_TIMEOUT")
                self.assertEqual(len(w.sent("click_entity")), int(late == "set_paused"))
                self.assertEqual(len(w.sent("set_paused")), 1)


class PauseEvidence(unittest.TestCase):
    def test_concurrent_warning_during_settlement_is_linked_to_this_decision(self):
        for kind in ("Q", "QH", "QR", "UQ"):
            orders = [queue(BUILD)]
            if "U" in kind:
                orders.append(UNBLOCK)
            if "H" in kind:
                orders.append(RETREAT)
            if "R" in kind:
                orders.append(spec())
            setup = SETUP + HERO + "advance=nil\n"
            if "U" in kind:
                setup += BLOCK
            setup += """
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused and (not c.tower.blocked or not next(c.ui.click_proxies)) then
        e.nav_path.ni=P:get_end_node(1)-3
        e.pos=P.paths[1][1][e.nav_path.ni]
    end
end
"""
            with self.subTest(kind=kind), battle(setup) as w:
                result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
                self.assertIn("leak_danger", result["standing_orders"]["other_pause_reasons"])
                rec = w.session._recorder
                d, = rec.decisions
                self.assertEqual(d["tick"], result["battle"]["tick"])
                self.assertIn("leak_danger", d.get("other_pause_reasons", []))
                self.assertEqual(d["pause_tick"], w.actions[0]["trigger_tick"])
                self.assertLess(d["pause_tick"], d["tick"])
                self.assertEqual(rec._before_loss({"seq": d["event_seq"] + 1})["warnings"], [0])
                self.assertEqual(rec._before_loss({"seq": d["event_seq"]})["warnings"], [])
                w.session.execute(max_seconds=.5, pause_on=[])
                self.assertEqual(len(rec.decisions), 2)
                self.assertNotIn("pause_tick", rec.decisions[-1])
                self.assertNotIn("leak_danger", rec.decisions[-1].get("other_pause_reasons", []))

    def test_prior_pause_on_a_new_call_is_not_warning_evidence(self):
        for game in GAMES:
            for primary, secondary in [("gold_threshold", "leak_danger"), ("leak_danger", "gold_threshold")]:
                setup = f"""
before=function(cmd,p)
    if cmd=="get_state" and p.poll_epoch then
        bridge.tracker.last_auto_pause={{tick=300,reason="{primary}"}}
        bridge.tracker.other_pause_reasons={{"{secondary}"}}
    end
end
"""
                with self.subTest(game=game, primary=primary), battle(setup, game) as w:
                    report = w.run(BUILD)["standing_orders"]
                    d, = w.session._recorder.decisions
                    self.assertNotIn("pause_tick", d)
                    self.assertNotIn("other_pause_reasons", d)
                    self.assertEqual(w.session._recorder._before_loss({"tick": 302})["warnings"], [])
                    self.assertEqual(report["handoff"], "stale_pause")
                    self.assertNotIn("other_pause_reasons", report)
                    self.assertFalse(w.actions)
