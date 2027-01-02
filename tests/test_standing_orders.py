"""Exercise the four-tool boundary and execute loop with an offline, scripted bridge."""

import asyncio
import json
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import patch

from mcp_bridge.server import create_server
from mcp_bridge.session import TacticalSession
from tactics.bridge_client import BridgeCommandError, BridgeConnectionError, BridgeProtocolError
from tactics.executor import MAX_ACTIONS, MAX_RESUMES
from tests.support.bridge import make_initial_state
from tests.support.luajit import GAMES

ORDER = [{"type": "tower_unblock"}]


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def block(*flags, primary="tower_blocked", others=None, first_id=501):
    def pause(b):
        b.state.update(towers=[], interactables=[], other_pause_reasons=others)
        for n, clickable in enumerate(flags or (True,)):
            holder, entity = f"{n + 1:02}", first_id + n
            info = dict(clickable=clickable, blocker_id=entity, required_clicks=3, block_count=1)
            b.state["towers"].append(dict(b.tower, id=101+n, holder_id=holder, blocked=True, block_info=info))
            if clickable:
                b.state["interactables"].append(dict(id=entity, target_tower_id=101+n, target_holder_id=holder,
                                                     kind="tower_unblock", ready=True, required_clicks=3))
            b.events.append(dict(seq=len(b.events)+1, tick=b.tick, type="tower_blocked", wave=1,
                                 data=dict(holder_id=holder, tower_id=101+n, block_info=info)))
        b.state.update(last_auto_pause=dict(reason=primary, tick=b.tick, detail=b.events[-len(flags or (True,))]["data"]),
                       event_seq=len(b.events))
    return pause


class Battle:
    """Only request() is replaced. Exercise real client parameter serialization."""

    def __init__(self, case, *stops, game="kr1"):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.session = TacticalSession(data_dir=tmp.name, poll_interval=0)
        self.session._client.request = self.request
        self.state = make_initial_state()
        self.state.update(game=game, event_epoch=7, gui_hidden=False)
        self.tower = self.state["towers"][1]
        self.stops = list(stops)
        self.events, self.calls, self.clicks, self.resumes = [], [], [], []
        self.after_click = lambda data: None
        self.after_resume = lambda data: None
        self.guarded = True

    @property
    def tick(self):
        return self.state["battle"]["tick"]

    def advance(self, n):
        self.state["battle"].update(tick=self.tick+n, tick_ts=(self.tick+n)/60)

    def receipt(self):
        return dict(tick=self.tick, tick_ts=self.tick/60, wave=1, gold_before=320, gold_after=320,
                    event_seq=len(self.events))

    def request(self, cmd, params=None):
        self.calls.append((cmd, deepcopy(params)))
        if cmd == "get_state":
            state = deepcopy(self.state)
            if params.get("order_probe") and state.get("battle"):
                state["simulation_ts"] = self.tick / 60
            return state
        if cmd == "get_events":
            return dict(events=self.events[params["since_seq"]:], last_seq=len(self.events),
                        event_epoch=self.state["event_epoch"])
        if cmd == "configure_auto_pause":
            self.state.update(last_auto_pause=None, other_pause_reasons=None)
            return {"guarded_pause": self.guarded} if "guard_epoch" in params else {}
        if cmd == "set_paused":
            data = {"paused": params["paused"], "receipt": self.receipt()}
            self.state.update(paused=True, last_auto_pause=None, other_pause_reasons=None)
            if not params["paused"]:
                if "pause_guard" in params and not params["pause_guard"].get("initial"):
                    self.resumes.append(params["pause_guard"])
                    self.after_resume(data)
                self.advance(60)
                if self.stops:
                    self.stops.pop(0)(self)
                else:
                    self.state["last_auto_pause"] = dict(reason="wave_start", tick=self.tick)
            return data
        if cmd != "click_entity":
            raise AssertionError(cmd)
        assert self.state["paused"] and self.state["active_slot_idx"] == 3
        self.clicks.append(params)
        item = next(i for i in self.state["interactables"] if i["id"] == params["entity_id"])
        tower = next(t for t in self.state["towers"] if t["id"] == item["target_tower_id"])
        self.state["interactables"].remove(item)
        tower.update(blocked=False)
        tower.pop("block_info")
        self.advance(5)
        data = dict(receipt=self.receipt(), kind="tower_unblock", entity_id=item["id"], clicks_applied=3,
                    pulse_ticks=5, still_clickable=False, target_tower_blocked=False,
                    target_tower_id=tower["id"], target_holder_id=tower["holder_id"])
        self.after_click(data)
        return data

    def release(self, data):
        """Keep the tower blocked after the native click proxy has gone."""
        tower = next(t for t in self.state["towers"] if t["id"] == data["target_tower_id"])
        info = dict(clickable=False, releasing=True, block_count=1, blocker_id=data["entity_id"])
        tower.update(blocked=True, block_info=info)
        data.update(target_tower_blocked=True, target_tower_releasing=True)
        return info

    def run(self, **kw):
        return self.session.execute(standing_orders=ORDER, **kw)[0]


class StandingOrders(unittest.TestCase):
    def error(self, b, code, **kwargs):
        with self.assertRaises(BridgeCommandError) as caught:
            b.run(**kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertIn("standing_orders", caught.exception.detail)
        self.assertIsNone(b.session._running_config)
        return caught.exception.detail["standing_orders"]

    def test_legacy_and_empty_orders_same_payload_wire_calls_and_blackbox(self):
        def transcript(**kw):
            b = Battle(self, block())
            with patch("mcp_bridge.session.time", Clock()):
                result, _ = b.session.execute(**kw)
                view, _ = b.session.observe()
            for payload in [result, view]:
                self.assertNotIn("standing_orders", payload)
            self.assertEqual(result["stop_reason"], "tower_blocked")
            self.assertFalse(b.clicks or b.resumes)
            self.assertEqual([p for c, p in b.calls if c == "set_paused"], [{"paused": False}])
            self.assertNotIn("guard_epoch", next(p for c, p in b.calls if c == "configure_auto_pause"))
            rec = b.session._recorder
            return json.dumps([result, view, b.calls, rec.actions, rec.decisions, rec.execute_configs])
        baseline = transcript()
        self.assertEqual(transcript(standing_orders=[]), baseline)
        self.assertEqual(transcript(standing_orders=None), baseline)

    def test_strict_schema_before_io(self):
        b = Battle(self)
        for value in ({}, "", False, [None], [{}], ORDER * 2, [{"type": "cast_ability"}],
                      [{"type": "tower_unblock", "if": "x > 1"}], [{"type": "tower_unblock", "cmd": "sell_tower"}],
                      *[[dict(ORDER[0], max_actions=v)] for v in (True, 0, 33, "1", 1.0)]):
            with self.subTest(value=value), self.assertRaises(BridgeCommandError) as error:
                b.session.execute(standing_orders=value)
            self.assertEqual(error.exception.code, "INVALID_PARAMS")
        self.assertEqual(b.calls, [])
        with self.assertRaises(BridgeCommandError):
            b.run(pause_on=["leak_danger"])
        self.assertEqual(b.calls, [])

    def test_mcp_surface_and_live_argument_binding_offline(self):
        b = Battle(self, block())
        mcp, _ = create_server(session=b.session)
        tools = asyncio.run(mcp.list_tools())
        self.assertEqual(sorted(t.name for t in tools), ["act", "execute", "inspect", "observe"])
        self.assertEqual([t.name for t in tools if "standing_orders" in t.input_schema["properties"]], ["execute"])
        result = asyncio.run(mcp.call_tool("execute", {"standing_orders": ORDER}))
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(json.loads(result.content[0].text)["standing_orders"]["resumes"], 1)

    def test_all_titles_timed_clickable_and_mixed(self):
        for game in GAMES:
            for flags in [(False,), (True, False), (True,)]:
                with self.subTest(game=game, flags=flags):
                    b = Battle(self, block(*flags), game=game)
                    result = b.run()
                    report = result["standing_orders"]
                    self.assertEqual(len(b.clicks), int(all(flags)))
                    self.assertEqual(report["resumes"], int(all(flags)))
                    self.assertEqual(report["handoff"], "wave_start" if all(flags) else "not_clickable")
                    self.assertEqual(result["stop_reason"], "wave_start" if all(flags) else "tower_blocked")
                    self.assertTrue(b.state["paused"])
                    self.assertEqual(len([c for c, _ in b.calls if c == "get_state"]), 4 if all(flags) else 2)

    def test_any_conflict_immediately_hands_back_without_touching_a_tower(self):
        for reason in ("leak_danger", "life_lost", "tower_destroyed", "hero_died", "new_enemy_type",
                       "path_activated", "gold_threshold", "other_unknown", "max_run_seconds"):
            for primary, others in (("tower_blocked", ["tower_blocked", reason]), (reason, ["tower_blocked"])):
                with self.subTest(primary=primary, others=others):
                    b = Battle(self, block(True, True, primary=primary, others=others))
                    result = b.run()
                    self.assertEqual(result["standing_orders"]["handoff"], "conflicting_pause")
                    self.assertEqual(result["standing_orders"]["other_pause_reasons"], others)
                    self.assertEqual(result["stop_reason"], primary)
                    self.assertTrue(b.state["paused"])
                    self.assertFalse(b.clicks or b.resumes)

    def test_multiple_towers_one_decision_receipts_and_original_event_cursor(self):
        b = Battle(self, block(True, True, True))
        result = b.run()
        self.assertEqual([x["holder_id"] for x in result["standing_orders"]["executed"]], ["01", "02", "03"])
        self.assertEqual([x["seq"] for x in result["new_events"]], [1, 2, 3])
        self.assertEqual(len(b.resumes), 1)
        rec = b.session._recorder
        self.assertEqual(len(rec.decisions), 1)
        self.assertEqual([a["cmd"] for a in rec.actions], ["click_entity"] * 3 + ["set_paused"])
        self.assertEqual([a["tick"] for a in rec.actions], [185, 190, 195, 195])
        for action in rec.actions:
            self.assertEqual((action["source"], action["trigger_reason"], action["trigger_tick"]),
                             ("standing_order", "tower_blocked", 180))
            self.assertEqual(action["receipt"]["tick"], action["tick"])
            self.assertTrue(action["ok"])
        self.assertEqual(rec.execute_configs[0]["standing_orders"], [dict(ORDER[0], max_actions=MAX_ACTIONS)])
        b.session.act([{"cmd": "set_paused", "paused": True}])
        self.assertNotIn("source", rec.actions[-1])
        view, _ = b.session.observe()
        self.assertNotIn("standing_orders", view)
        self.assertEqual(view["new_events"], [])

    def test_simulation_budget_includes_all_pauses_and_native_settlement(self):
        b = Battle(self, block(True, True), block(first_id=601))
        b.run(max_seconds=6)
        self.assertEqual(len(b.resumes), 2)
        self.assertAlmostEqual(b.resumes[0]["max_run_seconds"], 6 - 1 - 10/60)
        self.assertAlmostEqual(b.resumes[1]["max_run_seconds"], 6 - 2 - 15/60)
        short = Battle(self, block())
        self.assertEqual(short.run(max_seconds=1.05)["standing_orders"]["handoff"], "simulation_budget")
        self.assertFalse(short.clicks or short.resumes)

    def test_watchdog_has_one_deadline_including_paused_work(self):
        clock = Clock()
        b = Battle(self, block(), block(first_id=601))
        b.after_click = lambda _: clock.sleep(.6)
        with patch("mcp_bridge.session.time", clock):
            self.error(b, "WATCHDOG_TIMEOUT", watchdog_override=1.0)
        self.assertEqual((len(b.clicks), len(b.resumes)), (2, 1))
        self.assertTrue(b.state["paused"])

    def test_release_and_clear_are_recorded_at_receipt_without_extra_ticks(self):
        b = Battle(self, block(True, True, True))

        def settle(data):
            if len(b.clicks) == 2:
                b.state["towers"][0].update(blocked=False)
                b.state["towers"][0].pop("block_info")
            else:
                b.release(data)

        b.after_click = settle
        report = b.run(max_seconds=5)["standing_orders"]
        self.assertEqual(report["resumes"], 1)
        self.assertAlmostEqual(b.resumes[0]["max_run_seconds"], 5 - 1 - 15/60)
        self.assertEqual([row["blocker_id"] for row in report["executed"]], [501, 502, 503])
        statuses = ["releasing", "cleared", "releasing"]
        self.assertEqual([row["status"] for row in report["executed"]], statuses)
        actions = b.session._recorder.actions
        self.assertEqual([row.get("status") for row in actions], statuses + [None])
        self.assertEqual([row["tick"] for row in actions], [185, 190, 195, 195])
        self.assertIs(actions[0]["target_tower_releasing"], True)
        self.assertIs(actions[0]["target_tower_blocked"], True)
        self.assertNotIn("target_tower_releasing", actions[1])

    def test_release_must_still_match_the_accepted_blocker_before_each_write(self):
        for change in ({"releasing": False}, {"releasing": 1}, {"blocker_id": 802},
                       {"block_count": 2}, {"clickable": True}):
            with self.subTest(change=change):
                b = Battle(self, block(True, True, True))

                def changed(data):
                    b.release(data)
                    if len(b.clicks) == 2:
                        b.state["towers"][0]["block_info"].update(change)

                b.after_click = changed
                report = b.run()["standing_orders"]
                self.assertEqual((len(b.clicks), len(b.resumes)), (2, 0))
                self.assertIn(report["handoff"], ("unconfirmed_tower", "not_clickable"))
                self.assertTrue(b.state["paused"])

    def test_unseen_release_or_another_lock_cannot_be_skipped(self):
        def unknown(b):
            block(True, False)(b)
            b.state["towers"][1]["block_info"]["releasing"] = True

        b = Battle(self, unknown)
        b.run()
        self.assertFalse(b.clicks or b.resumes)
        for clickable in (True, False):
            b = Battle(self, block())

            def added(data):
                b.release(data)
                b.state["towers"].append(dict(b.tower, id=102, holder_id="02", blocked=True,
                                              block_info=dict(clickable=clickable, blocker_id=502, block_count=1)))
                if clickable:
                    b.state["interactables"].append(dict(id=502, target_tower_id=102, target_holder_id="02",
                                                         kind="tower_unblock", ready=True))

            b.after_click = added
            self.assertEqual(b.run()["standing_orders"]["handoff"], "board_changed" if clickable else "not_clickable")
            self.assertEqual((len(b.clicks), len(b.resumes)), (1, 0))

    def test_releasing_does_not_reset_resume_limit_or_permit_repeated_clicks(self):
        for last_id, why in ((501, "repeated_blocker"), (501 + MAX_RESUMES, "resume_limit")):
            count = 1 if last_id == 501 else MAX_RESUMES
            b = Battle(self, *[block(first_id=501 + n) for n in range(count)], block(first_id=last_id))
            b.after_click = b.release
            report = b.run(max_seconds=30)["standing_orders"]
            self.assertEqual((len(b.clicks), report["resumes"], report["handoff"]), (count, count, why))
            self.assertAlmostEqual(b.resumes[-1]["max_run_seconds"], 30 - count * (1 + 5/60))

    def test_action_and_resume_limits_cannot_loop_or_split_a_stop(self):
        b = Battle(self, block(True, True))
        result, _ = b.session.execute(standing_orders=[dict(ORDER[0], max_actions=1)])
        self.assertEqual(result["standing_orders"]["handoff"], "action_limit")
        self.assertFalse(b.clicks or b.resumes)
        b = Battle(self, block(*([True] * (MAX_ACTIONS + 1))))
        self.assertEqual(b.run()["standing_orders"]["handoff"], "action_limit")
        self.assertFalse(b.clicks or b.resumes)
        b = Battle(self, *[block(first_id=501+n) for n in range(MAX_RESUMES+1)])
        self.assertEqual(b.run(max_seconds=60)["standing_orders"]["handoff"], "resume_limit")
        self.assertEqual((len(b.clicks), len(b.resumes)), (MAX_RESUMES, MAX_RESUMES))
        b = Battle(self, block(), block())
        self.assertEqual(b.run()["standing_orders"]["handoff"], "repeated_blocker")
        self.assertEqual(len(b.clicks), 1)

    def test_pause_and_target_must_be_fresh_and_consistent(self):
        for modify in (
            lambda b: b.state["last_auto_pause"].update(tick=b.tick-1),
            lambda b: b.state["interactables"][0].update(kind="click_enemy"),
            lambda b: b.state["interactables"][0].update(target_holder_id="1"),
            lambda b: b.state["towers"][0]["block_info"].update(clickable=1),
            lambda b: b.state["towers"][0]["block_info"].update(required_clicks=11),
            lambda b: b.state.update(gui_hidden=True),
        ):
            def stop(b):
                block()(b)
                modify(b)
            b = Battle(self, stop)
            b.run()
            self.assertFalse(b.clicks or b.resumes)

    def test_missing_lua_guard_fails_before_unpause(self):
        b = Battle(self)
        b.guarded = False
        self.error(b, "GUARD_UNAVAILABLE")
        self.assertNotIn("set_paused", [c for c, _ in b.calls])

    def test_slot_gate_at_start_stop_and_between_clicks_or_before_resume(self):
        for slot, code in [(None, "NO_ACTIVE_SLOT"), (1, "SLOT_1_PROTECTED"), (2, "SLOT_3_REQUIRED"),
                           ("3", "SLOT_3_REQUIRED")]:
            with self.subTest(slot=slot):
                b = Battle(self)
                b.state["active_slot_idx"] = slot
                self.error(b, code)
                self.assertEqual(len(b.calls), 1)

                def invalid(b):
                    block()(b)
                    b.state["active_slot_idx"] = slot
                b = Battle(self, invalid)
                self.error(b, code)
                self.assertFalse(b.clicks or b.resumes)
                for n in (1, 2):
                    b = Battle(self, block(*([True]*n)))
                    b.after_click = lambda _: b.state.update(active_slot_idx=slot)
                    self.error(b, code)
                    self.assertEqual((len(b.clicks), len(b.resumes)), (1, 0))

    def test_settlement_fails_fast_on_missing_unsettled_or_inconsistent_receipt(self):
        for update, code in [
            ({"receipt": None}, "RECEIPT_UNAVAILABLE"), ({"receipt": {"tick": 1}}, "RECEIPT_UNAVAILABLE"),
            ({"settled": False}, "UNSETTLED"), ({"still_clickable": True}, "UNSETTLED"),
            ({"target_tower_blocked": True}, "UNSETTLED"), ({"target_tower_id": 99}, "UNSETTLED"),
            ({"target_tower_blocked": True, "target_tower_releasing": 1}, "UNSETTLED"),
            ({"target_tower_blocked": True, "target_tower_releasing": True, "still_clickable": True}, "UNSETTLED"),
            ({"target_tower_releasing": True}, "UNSETTLED"),
            ({"target_tower_blocked": True, "target_tower_releasing": True, "receipt": None}, "RECEIPT_UNAVAILABLE"),
        ]:
            with self.subTest(update=update):
                b = Battle(self, block(True, True))
                b.after_click = lambda data: data.update(update)
                report = self.error(b, code)
                self.assertEqual((len(b.clicks), len(b.resumes), report["executed"]), (1, 0, []))
                action, = b.session._recorder.actions
                self.assertEqual(action["error_code"], code)
                self.assertFalse(action["ok"])

    def test_write_errors_and_disconnect_are_never_replayed(self):
        for failure in (BridgeCommandError("INVALID_TARGET", "gone"), BridgeConnectionError("lost"),
                        BridgeProtocolError("bad reply")):
            for when in ("after_click", "after_resume"):
                with self.subTest(failure=failure, when=when):
                    b = Battle(self, block())
                    def fail(_):
                        raise failure
                    setattr(b, when, fail)
                    with self.assertRaises(BridgeCommandError) as caught:
                        b.run()
                    code = failure.code if isinstance(failure, BridgeCommandError) else "RECEIPT_UNAVAILABLE"
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(caught.exception.detail["standing_orders"]["handoff"], code)
                    self.assertEqual((len(b.clicks), len(b.resumes)), (1, int(when == "after_resume")))
                    row = b.session._recorder.actions[-1]
                    self.assertEqual(row["error_code"], code)
                    self.assertEqual(row["source"], "standing_order")
                    if code == "RECEIPT_UNAVAILABLE":
                        self.assertEqual(row["settlement"], "unknown")
                    if isinstance(failure, BridgeConnectionError):
                        path, = b.session.runs_dir.glob("*.json")
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["actions"][-1], row)

    def test_unconfirmed_resume_stops_and_reports_already_completed_work(self):
        b = Battle(self, block(), block(first_id=601))
        b.after_resume = lambda data: data.pop("receipt")
        report = self.error(b, "RECEIPT_UNAVAILABLE")
        self.assertEqual((len(b.clicks), len(b.resumes), report["resumes"]), (1, 1, 0))
        self.assertEqual([row["holder_id"] for row in report["executed"]], ["01"])

    def test_fresh_call_after_success_does_not_inherit_authorization(self):
        b = Battle(self, block())
        self.assertEqual(b.run()["standing_orders"]["resumes"], 1)
        b.stops.append(block(first_id=601))
        result, _ = b.session.execute()
        self.assertEqual(result["stop_reason"], "tower_blocked")
        self.assertNotIn("standing_orders", result)
        self.assertEqual((len(b.clicks), len(b.resumes)), (1, 1))

    def test_conflict_or_board_change_during_settlement_ends_order(self):
        for change in (lambda b: b.state.update(other_pause_reasons=["leak_danger"]),
                       lambda b: b.state["battle"].update(lives=19),
                       lambda b: b.state["towers"].pop(0),
                       lambda b: b.state.update(paused=False)):
            b = Battle(self, block(True, True))
            b.after_click = lambda _: change(b)
            b.run()
            self.assertEqual((len(b.clicks), len(b.resumes)), (1, 0))

    def test_switch_retry_popup_exit_and_outcome_invalidate_before_next_write(self):
        for change, reason in [
            (lambda b: b.state.update(event_epoch=8), "battle_changed"),
            (lambda b: b.state["battle"].update(level_idx=2), "battle_changed"),
            (lambda b: b.state.update(notification_open=True), "notification_open"),
            (lambda b: b.state.update(in_battle=False, battle=None), "left_battle"),
            (lambda b: b.state["battle"].update(game_outcome={"victory": True, "stars": 3}), "game_outcome"),
        ]:
            with self.subTest(reason=reason):
                b = Battle(self, block(True, True))
                b.after_click = lambda _: change(b)
                self.assertEqual(b.run()["stop_reason"], reason)
                self.assertEqual((len(b.clicks), len(b.resumes)), (1, 0))
        b = Battle(self, block())
        b.after_click = lambda _: b.state.update(pause_menu_open=True)
        self.error(b, "PAUSE_MENU_OPEN")
        self.assertFalse(b.resumes)

    def test_event_during_click_is_returned_and_no_resume_follows(self):
        b = Battle(self, block())
        def leaked(_):
            b.events.append(dict(seq=2, tick=b.tick, type="enemy_leaked", wave=1, data={"lives_cost": 1}))
            b.state["event_seq"] = 2
        b.after_click = leaked
        result = b.run()
        self.assertEqual(result["standing_orders"]["handoff"], "event_during_settlement")
        self.assertFalse(b.resumes)
        self.assertEqual([e["type"] for e in result["new_events"]], ["tower_blocked", "enemy_leaked"])

    def test_disconnect_on_read_expires_and_next_unarmed_call_stays_manual(self):
        b = Battle(self, block(), block())
        attempts = 0
        def drop(cmd, params=None):
            nonlocal attempts
            if cmd == "get_state" and b.clicks:
                attempts += 1
                raise BridgeConnectionError("disconnect after receipt")
            return b.request(cmd, params)
        b.session._client.request = drop
        self.error(b, "CONNECTION_LOST")
        self.assertEqual(attempts, 1)
        b.session._client.request = b.request
        result, _ = b.session.execute()
        self.assertEqual(result["stop_reason"], "tower_blocked")
        self.assertNotIn("standing_orders", result)
        self.assertEqual((len(b.clicks), len(b.resumes)), (1, 0))
