"""Standing order combinations and hazards between native settlement ticks."""

import unittest
from itertools import combinations

from tactics.bridge_client import BridgeCommandError
from tests.support.luajit import GAMES
from tests.support.orders import BLOCK, BLOCK_SETUP, BUILD, UNBLOCK, battle, queue
from tests.support.reinforcements import HERO, POINTS, RETREAT, SAFE, SETUP, spec


def simultaneous(game, selected, leak=False):
    x, y = POINTS[game]
    orders = {"Q": queue(BUILD), "U": UNBLOCK, "R": spec(game), "H": dict(RETREAT, to=dict(x=x, y=y))}
    # KR2/3 exercise the authorization even though the clickable blocker is KR1-only.
    click = game == "kr1" and "U" in selected
    setup = SETUP + HERO + (BLOCK if click else "")
    setup += f"""
advance=function()
    if {"not c.tower.blocked" if click else "store.tick~=301"} then return end
    advance=nil
    h.health.hp=30
    block_unit()
    store.player_gold=300
    {"enemy(kind,P:get_end_node(1)-2)" if leak else ""}
end
"""
    return setup, [orders[key] for key in selected]


class OrderMatrix(unittest.TestCase):
    def test_all_subsets_including_no_orders_on_each_native_vm(self):
        commands = dict(H="move_hero", R="cast_ability", U="click_entity", Q="build_tower")
        for game in GAMES:
            for size in range(5):
                for keys in combinations("QURH", size):
                    setup, orders = simultaneous(game, keys)
                    with self.subTest(game=game, orders=keys), battle(setup, game) as w:
                        result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
                        expected = [cmd for key, cmd in commands.items()
                                    if key in keys and (key != "U" or game == "kr1")]
                        self.assertEqual(result["stop_reason"], "max_run_seconds")
                        self.assertEqual([a["cmd"] for a in w.actions], expected + (["set_paused"] if expected else []))
                        if not orders:
                            self.assertNotIn("standing_orders", result)
                            self.assertFalse(w.guards)
                            continue
                        report = result["standing_orders"]
                        self.assertEqual(len(report["executed"]), len(expected))
                        self.assertEqual(report["resumes"], int(bool(expected)))
                        self.assertEqual(report.get("remaining", []), [])
                        self.assertTrue(all(a["ok"] for a in w.actions))
                        if expected:
                            tick = 363 if "U" in keys and game == "kr1" else 301
                            self.assertEqual({a["trigger_tick"] for a in w.actions}, {tick})
                            self.assertAlmostEqual(w.guards[-1]["max_run_seconds"] + w.actions[-1]["tick_ts"], 13)

    def test_same_tick_leak_vetoes_every_nonempty_subset_in_both_positions(self):
        for size in range(1, 5):
            for keys in combinations("QURH", size):
                for primary in (True, False):
                    setup, orders = simultaneous("kr1", keys, leak=True)
                    # Reorder the native hits without adding or removing any reason.
                    setup += f"""
before=function(cmd,p)
    if cmd~="get_state" or not p.poll_epoch then return end
    local lap,other=bridge.tracker.last_auto_pause,bridge.tracker.other_pause_reasons
    if (lap.reason=="leak_danger")~={str(primary).lower()} then
        for i,r in ipairs(other) do
            if (r=="leak_danger")=={str(primary).lower()} then
                lap.reason,other[i],lap.detail=r,lap.reason,nil
                break
            end
        end
    end
end
"""
                    with self.subTest(orders=keys, leak_primary=primary), battle(setup) as w:
                        result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
                        report = result["standing_orders"]
                        self.assertEqual(result["stop_reason"] == "leak_danger", primary)
                        self.assertEqual("leak_danger" in report["other_pause_reasons"], not primary)
                        self.assertEqual(report["handoff"], "conflicting_pause")
                        self.assertEqual((report["executed"], report["resumes"]), ([], 0))
                        self.assertFalse(w.actions)
                        self.assertEqual(len(w.guards), 1)

    def test_only_a_native_primary_leak_is_acknowledged(self):
        # A real gold stop follows an acknowledged primary leak without a repeat.
        with battle(SETUP + "enemy(kind,P:get_end_node(1)-2)") as w:
            first = w.session.execute(max_seconds=1, pause_on=SAFE)[0]
            self.assertEqual(first["stop_reason"], "leak_danger")
            result = w.run(BUILD, pause_on=SAFE)
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertEqual([a["cmd"] for a in w.actions], ["build_tower", "set_paused"])
        # A simultaneous secondary alert must still fire on the next ordinary advance.
        setup, orders = simultaneous("kr1", "U", leak=True)
        with battle(setup) as w:
            first = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
            self.assertEqual(first["stop_reason"], "tower_blocked")
            self.assertEqual(first["standing_orders"]["other_pause_reasons"], ["leak_danger"])
            second = w.session.execute(max_seconds=1, pause_on=SAFE)[0]
            self.assertEqual(second["stop_reason"], "leak_danger")
            self.assertEqual(second["battle"]["tick"], first["battle"]["tick"] + 1)
            self.assertFalse(w.actions)

    def test_drained_queue_and_spent_watches_leave_one_authorized_unblock(self):
        setup = SETUP + HERO + BLOCK_SETUP + """
local d=put("tower_archer_1","04")
btn.cooldown_time=.15
advance=function()
    if store.tick==301 then
        block_unit()
        h.health.hp=30
        block(c)
    elseif store.tick==310 then h.health.hp=60
    elseif store.tick==320 then
        h.health.hp=30
        btn:set_mode("ready")
    elseif store.tick==380 then block(d) end
end
"""
        with battle(setup) as w:
            orders = [RETREAT, spec(), queue(BUILD), dict(UNBLOCK, max_actions=1)]
            result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
            report = result["standing_orders"]
            self.assertEqual((result["stop_reason"], report["handoff"]), ("tower_blocked", "action_limit"))
            self.assertEqual(report["remaining_actions"], {"hero_retreat": 0, "reinforcements": 0})
            self.assertEqual((report["remaining"], report["resumes"]), ([], 2))
            self.assertEqual([g["gold_threshold"] for g in w.guards], [70, 0, 0])
            self.assertEqual([(a["cmd"], a["trigger_tick"]) for a in w.actions], [
                ("move_hero", 301), ("cast_ability", 301), ("build_tower", 301), ("set_paused", 301),
                ("click_entity", 364), ("set_paused", 364),
            ])

    def test_new_leak_on_stopped_frame_vetoes_write_or_resume_without_consuming_alert(self):
        for action, order, setup in (("click_entity", UNBLOCK, BLOCK), ("build_tower", queue(BUILD), "")):
            for command in (action, "set_paused"):
                scenario = SETUP + setup + f"""
local danger,tracks,alerts
before=function(cmd,p)
    if cmd=="{command}" and not p.pause_guard.initial then
        danger=enemy(kind,P:get_end_node(1)-2)
        tracks,alerts=bridge.tracker.leak_tracks,bridge.tracker.leak_alert_tier
    end
end
after=function(cmd)
    if danger and cmd=="{command}" then
        assert(tracks==bridge.tracker.leak_tracks and alerts==bridge.tracker.leak_alert_tier)
        assert(not tracks[danger.id] and store.paused)
    end
end
"""
                with self.subTest(action=action, command=command), battle(scenario) as w:
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=[order])
                    report = caught.exception.detail["standing_orders"]
                    self.assertEqual(caught.exception.code, "STALE_PAUSE")
                    self.assertIn("leak_danger", report["other_pause_reasons"])
                    self.assertEqual(report["resumes"], 0)
                    self.assertEqual([row["cmd"] for row in w.actions if row["ok"]],
                                     [] if command == action else [action])
                    self.assertEqual((w.actions[-1]["cmd"], w.actions[-1]["ok"]), (command, False))


# Delay the entity replacement until step two. tower_upgrade debits on step one.
# The injected condition then disappears if an unsafe second tick runs.
def delayed_purchase(change):
    return f"""
local step=simulation.do_tick
local danger
simulation.do_tick=function()
    if not store.paused then step(); return end
    tick()
    if #removed==0 then
        sys:on_update(store.tick_length,store.tick_ts,store)
        {change}
    else
        if danger then store.entities[danger.id]=nil end
        flush()
    end
end
"""


class SettlementGuards(unittest.TestCase):
    def check_purchase_stop(self, w, both, reason=None):
        with self.assertRaises(BridgeCommandError) as caught:
            w.run(BUILD, both=both, pause_on=SAFE, hero_low_hp=.4)
        report = caught.exception.detail["standing_orders"]
        row, = w.actions
        self.assertEqual((row["cmd"], row["tick"], row["pulse_ticks"]), ("build_tower", 302, 1))
        self.assertLess(row["gold_after"], row["gold_before"])
        self.assertFalse(row["ok"])
        self.assertEqual(caught.exception.code, "UNSETTLED")
        self.assertTrue(report["head_unconfirmed"])
        self.assertEqual((report["remaining"], report["executed"], report["resumes"]), ([BUILD], [], 0))
        self.assertEqual((len(w.guards), len(w.sent("build_tower"))), (1, 1))
        if reason:
            self.assertIn(reason, report["other_pause_reasons"])
        if reason == "leak_danger":
            self.check_warning(w, 301, 302)

    def check_warning(self, w, start, end):
        rec = w.session._recorder
        decision, = rec.decisions
        self.assertTrue(decision["snapshot_unavailable"])
        self.assertEqual((decision["pause_tick"], decision["tick"]), (start, end))
        self.assertIn("leak_danger", decision["other_pause_reasons"])
        self.assertEqual(rec._before_loss({"seq": decision["event_seq"] + 1})["warnings"], [0])
        self.assertEqual(rec._before_loss({"tick": end})["warnings"], [])

    def test_first_step_transient_leak_or_slot_change_ends_delayed_purchase(self):
        for game in GAMES:
            for both in (False, True):
                for change, reason in (
                    ("danger=enemy(kind,P:get_end_node(1)-2)", "leak_danger"),
                    ("storage.active_slot_idx=2", None),
                    ("storage.active_slot_idx=nil", None),
                    ('storage.active_slot_idx="3"', None),
                ):
                    with self.subTest(game=game, unblock=both, change=change):
                        with battle(SETUP + delayed_purchase(change), game) as w:
                            self.check_purchase_stop(w, both, reason)

    def test_unowned_alerts_and_ui_changes_cut_short_settlement(self):
        for change, reason in (
            ("h.health.hp=30", "hero_low_hp"),
            ("h.health.dead=true; h.health.hp=0", "hero_died"),
            ("store.lives=19", "life_lost"),
            ("c.tower.blocked=true", "tower_blocked"),
            ('c.tower.destroy=true; require("hump.signal").emit("tower-removed",c)', "tower_destroyed"),
            ("gui.notiview.hidden=false", None),
            ("gui.pauseview.hidden=false", None),
            ("gui.manual_gui_hide=true", None),
        ):
            with self.subTest(change=change), battle(SETUP + HERO + delayed_purchase(change)) as w:
                self.check_purchase_stop(w, False, reason)

    def test_mid_burst_leak_stops_before_another_click_or_tower(self):
        # The click proxy is a real KR1 Vez'nan modifier, unavailable in KR2 and KR3.
        for both in (False, True):
            for transient in (True, False):
                setup = SETUP + BLOCK + """
block(put("tower_archer_1","04"))
local step=simulation.do_tick
local pulses,danger=0,nil
simulation.do_tick=function()
    step()
    if store.paused then
        pulses=pulses+1
        if pulses==2 then danger=enemy(kind,P:get_end_node(1)-2) end
        if pulses==3 and TRANSIENT then store.entities[danger.id]=nil end
    end
end
""".replace("TRANSIENT", str(transient).lower())
                with self.subTest(unblock_queue=both, transient=transient), battle(setup) as w:
                    orders = [UNBLOCK, queue(BUILD)] if both else [UNBLOCK]
                    with self.assertRaises(BridgeCommandError) as caught:
                        w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)
                    report = caught.exception.detail["standing_orders"]
                    self.assertEqual(caught.exception.code, "UNSETTLED")
                    self.assertIn("leak_danger", report["other_pause_reasons"])
                    self.assertEqual((report["executed"], report["resumes"]), ([], 0))
                    row, = w.actions
                    self.assertEqual((row["cmd"], row["pulse_ticks"], row["clicks_applied"]), ("click_entity", 2, 1))
                    self.assertTrue(row["early_stopped"])
                    self.check_warning(w, 363, 365)
                    self.assertFalse(row["ok"])
                    self.assertFalse(w.sent("build_tower"))
                    self.assertEqual((len(w.sent("click_entity")), len(w.guards)), (1, 1))
