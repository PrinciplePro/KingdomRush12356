"""Offline Batch 3C regressions. All run and note files are disposable."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from mcp_bridge.session import TacticalSession
from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError
from tactics.notes import (
    build_loadout_fingerprint, diff_loadout_against_note, load_note, note_for_loadout,
    note_path_for, update_note_from_analysis,
)
from tests.support.bridge import make_initial_state
from tests.support.luajit import native


KEY = dict(game_id="kr3", level_idx=1, level_mode=1, level_difficulty=2)


def opening(game="kr3", level=3):
    st = make_initial_state()
    st["game"] = game
    st["battle"].update(upgrades={"effective": {"archers": 2}, "raw": {"archers": 5}}, locked_towers=[])
    st["heroes"][0].update(
        level=level, progression={"mode": "stage_reset" if game == "kr1" else "persistent",
                                  "lv": level, "can_level_in_stage": True},
        skills=[{"name": "strike", "level": 2}],
    )
    st["enemies"] = []
    return st


def leak(**changes):
    return dict(dict(template_name="runner", path_index=1, enemy_id=37, armor=0.1, magic_armor=0,
                     lives_cost=1, flying=False, idle_gold=25, ready_abilities=[]), **changes)


def attempt(level=3, leaks=()):
    return {"key": KEY, "loadout": build_loadout_fingerprint(opening(level=level)),
            "leak_events": [dict(e, wave=5) for e in leaks], "total_lives_lost": sum(e["lives_cost"] for e in leaks)}


class Batch3C(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.session = TacticalSession(data_dir=self.root, poll_interval=0)
        self.addCleanup(self.session.close)
        self.client = self.session._client = Mock()
        self.client.get_events.return_value = {"events": [], "last_seq": 0}
        self.state = self.client.get_state.return_value = opening()
        self.session.observe()
        self.notes = self.session.notes_dir

    def test_legacy_read_is_pure_and_unscoped_aggregates_survive(self):
        old = {
            "key": KEY, "attempts_count": 4, "best_stars": 2,
            "observed_enemies": {"runner": {"armor": 0.9}},
            "observed_waves": {"2": {"paths": [1, 2], "enemies": {"runner": 7}}},
            "leak_facts": [{"wave": 2, "template_name": "runner", "occurrences": 9}],
            "attempt_history": [{"adjustments": ["legacy move"]}],
        }
        path = note_path_for(**KEY, data_dir=self.notes)
        self.assertEqual(path.name, "kr3_L01_m1_d2.json")
        path.parent.mkdir(parents=True)
        raw = json.dumps(old).encode()
        path.write_bytes(raw)
        result = self.session.inspect(target="notes")
        self.assertNotIn("loadout_changed", result)
        self.assertEqual(result["note"]["leak_facts"], [])
        self.assertEqual(self.session.observe()[0]["stage_notes"]["top_leak_facts"], [])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(result["note"]["other_loadouts"]["unassigned"]["attempts"], 1)
        self.assertEqual(result["note"]["other_loadouts"]["unassigned"]["missing_summaries"], 1)
        old["attempt_history"][0]["loadout_sig"] = "previous"
        path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(self.session.inspect(target="notes")["loadout_changed"]["previous_sig"], "previous")
        report = attempt(leaks=[leak()])
        update_note_from_analysis(report, data_dir=self.notes)
        saved = load_note(**KEY, data_dir=self.notes)
        self.assertEqual(saved["schema_version"], 2)
        self.assertEqual((saved["attempts_count"], saved["best_stars"]), (5, 2))
        for field in ("leak_facts", "observed_waves", "observed_enemies"):
            self.assertEqual(saved["legacy"][field], old[field])
        self.assertEqual(saved["attempt_history"][0], old["attempt_history"][0])
        self.assertEqual(self.session.inspect(target="notes")["note"]["leak_facts"][0]["occurrences"], 1)
        # Patch 2.6 knew hero and skills but not the persistent opening level.
        previous = deepcopy(report["loadout"])
        previous["heroes"][0].pop("initial_lv")
        previous["sig"] = "old"
        self.assertIsNone(diff_loadout_against_note({"last_loadout": previous}, report["loadout"]))

    def test_opening_level_clone_delayed_spawn_and_mid_battle_attachment(self):
        for gid in ("kr1", "kr2", "kr3"):
            with self.subTest(gid=gid):
                st, retry = opening(gid), opening(gid, 4)
                st["heroes"].insert(0, dict(st["heroes"][0], is_clone=True, level=8))
                fp = build_loadout_fingerprint(st)
                self.assertEqual(fp, build_loadout_fingerprint(build_loadout_report(st)))
                self.assertEqual(len(fp["heroes"]), 1)
                rec = BlackboxRecorder()
                rec.record_state(st)
                mid = deepcopy(retry)
                mid["battle"]["wave_group_number"] = 3
                rec.record_state(mid)
                self.assertEqual(rec.initial_loadout, fp)
                retry["battle"]["upgrades"]["raw"]["archers"] = 2
                if gid == "kr1":
                    retry["heroes"][0]["skills"][0]["level"] = 3
                    self.assertEqual(fp, build_loadout_fingerprint(retry))
                    self.assertNotIn("initial_lv", fp["heroes"][0])
                else:
                    changed = diff_loadout_against_note({"last_loadout": fp}, build_loadout_fingerprint(retry))
                    self.assertIn("initial_lv(hero_elves_archer): 3->4", changed["changes"])
                    self.assertEqual(fp["heroes"][0]["initial_lv"], 3)
                    delayed = BlackboxRecorder()
                    delayed.record_state(dict(st, heroes=st["heroes"][:1]))
                    delayed.record_poll(mid)
                    self.assertEqual(delayed.initial_loadout, build_loadout_fingerprint(retry))
                    late = BlackboxRecorder()
                    late.record_state(mid)
                    self.assertIsNone(late.initial_loadout["heroes"][0]["initial_lv"])
                    self.assertTrue(note_for_loadout({"attempt_history": []}, late.initial_loadout)["initial_lv_unknown"])
                retry["battle"]["upgrades"]["effective"]["archers"] = 1
                self.assertNotEqual(build_loadout_fingerprint(retry)["sig"], fp["sig"])

    def test_current_loadout_only_in_inspect_and_observe_even_after_switch_back(self):
        a = attempt(leaks=[leak()])
        a["formation"] = {"rallies": {"T1": {"x": 5, "y": 7}}}
        a["diagnostics"] = [{"kind": "LOCAL_LEAK", "tick": 300, "wave": 5}]
        a["observed_enemies"] = {"runner": {"first_seen_wave": 5, "flying": False}}
        b = attempt(4, [leak(template_name="flier", flying=True)])
        update_note_from_analysis(a, adjustments=["only A"], data_dir=self.notes)
        written, _ = update_note_from_analysis(b, adjustments=["only B"], data_dir=self.notes)
        result = self.session.inspect(target="notes")
        self.assertIn("loadout_changed", result)
        current = result["note"]
        self.assertEqual(current["other_loadouts"][b["loadout"]["sig"]], {"attempts": 1, "recorded_leaks": 1})
        self.assertNotIn("only B", json.dumps(current))
        self.assertEqual(len(current["attempt_history"]), 1)
        row = current["attempt_history"][0]
        self.assertEqual((row["formation"], row["diagnostics"]), (a["formation"], a["diagnostics"]))
        self.assertEqual(row["adjustments"], ["only A"])
        self.assertEqual([r["template_name"] for r in current["leak_facts"]], ["runner"])
        self.assertEqual(self.session.observe()[0]["stage_notes"]["top_leak_facts"], current["leak_facts"])
        self.assertEqual(summarize_state(self.state, stage_note=written)["stage_notes"]["top_leak_facts"],
                         current["leak_facts"])
        self.state["battle"]["wave_group_number"] = 2
        self.state["heroes"] = opening(level=4)["heroes"]
        self.assertEqual(self.session.observe()[0]["stage_notes"]["top_leak_facts"], current["leak_facts"])
        self.client.get_state.return_value = opening(level=5)
        self.session._reset_run_recorder(self.client.get_state.return_value)
        fresh = self.session.inspect(target="notes")["note"]
        self.assertIn("runner", fresh["observed_enemies"])
        self.assertEqual((fresh["leak_facts"], fresh["attempt_history"]), ([], []))
        self.assertEqual(self.session.observe()[0]["stage_notes"]["top_leak_facts"], [])

    def test_history_rolloff_rebuilds_all_leak_fields_without_phantom_counts(self):
        old = attempt(leaks=[leak(idle_gold=999, armor=0.8, ready_abilities=["old"], flying=True, lives_cost=4)])
        old["stars"] = 3
        multi = attempt(leaks=[leak(idle_gold=30, ready_abilities=["a"]), leak(armor=0.2, lives_cost=2)])
        for report in [old, multi, *([attempt(4)] * 17), attempt(leaks=[leak(idle_gold=40, ready_abilities=["b"])])]:
            update_note_from_analysis(report, data_dir=self.notes)
        before = self.session.inspect(target="notes")["note"]["leak_facts"][0]
        self.assertEqual((before["occurrences"], before["max_idle_gold"], before["flying"]), (4, 999, True))
        update_note_from_analysis(attempt(4), data_dir=self.notes)
        saved = load_note(**KEY, data_dir=self.notes)
        self.assertEqual(len(saved["attempt_history"]), 20)
        self.assertEqual((saved["attempts_count"], saved["best_stars"]), (21, 3))
        self.assertEqual(saved["attempt_history"][0]["leaks"][0]["occurrences"], 2)
        current = self.session.inspect(target="notes")["note"]
        self.assertEqual(current["leak_facts"], [{
            "wave": 5, "path_index": 1, "template_name": "runner", "occurrences": 3,
            "max_lives_cost": 2, "max_idle_gold": 40, "flying": False, "magic_armor": 0,
            "observed_ranges": {"armor": [0.1, 0.2]}, "unused_abilities_seen": ["a", "b"],
        }])
        for _ in range(19):
            update_note_from_analysis(attempt(4), data_dir=self.notes)
        self.assertEqual(self.session.inspect(target="notes")["note"]["leak_facts"], [])

    def test_post_outcome_adjustments_follow_attempt_even_with_same_second_retry(self):
        self.client.request.return_value = {"receipt": {"tick": 120}}
        self.session.act([{"cmd": "set_paused", "paused": True}], adjustments=["during A"])
        self.state["battle"]["game_outcome"] = {"victory": True, "stars": 3, "lives_left": 20}
        first = self.session.observe()[0]["attribution"]
        restart = dict(opening(), event_epoch=2)
        self.client.get_state.side_effect = [self.state, restart, restart]
        self.client.get_events.side_effect = lambda **kw: {"events": [], "event_epoch": kw.get("event_epoch")}
        self.state["battle"]["wave_group_number"] = 5
        self.session.act([{"cmd": "restart_level"}], adjustments=["  after   A "])
        self.client.get_state.side_effect = None
        self.client.get_state.return_value = restart
        self.session._recorder.started_at = Path(first["run_file"]).stem.split("_")[-1]
        self.session.act([{"cmd": "set_paused", "paused": True}], adjustments=["only B"])
        restart["battle"]["game_outcome"] = {"victory": False}
        second = self.session.observe()[0]["attribution"]
        self.assertNotEqual(first["run_file"], second["run_file"])
        history = load_note(**KEY, data_dir=self.notes)["attempt_history"]
        self.assertEqual([row["attempt_id"] for row in history], [1, 2])
        self.assertEqual([row["adjustments"] for row in history], [["during A", "after A"], ["only B"]])

    def test_late_adjustment_uses_attempt_id_and_never_falls_back_to_last_row(self):
        self.state["battle"]["game_outcome"] = {"victory": False}
        self.session.observe()
        update_note_from_analysis(attempt(4), adjustments=["second"], data_dir=self.notes)
        self.session._finalize_run(adjustments=["first"])
        history = load_note(**KEY, data_dir=self.notes)["attempt_history"]
        self.assertEqual([row["adjustments"] for row in history], [["first"], ["second"]])
        for _ in range(19):
            update_note_from_analysis(attempt(), data_dir=self.notes)
        with self.assertRaisesRegex(BridgeCommandError, "ATTEMPT_NOT_FOUND"):
            self.session.act([{"cmd": "restart_level"}], adjustments=["expired"])
        self.client.request.assert_not_called()
        self.assertNotIn("expired", json.dumps(load_note(**KEY, data_dir=self.notes)))

    def test_observed_stats_ranges_across_polls_and_runs_preserve_passives(self):
        rec = BlackboxRecorder()
        rec.record_state(opening())
        st = opening()
        st["battle"]["wave_group_number"] = 1
        base = dict(id=1, template_name="runner", hp_max=80, armor=0.2, magic_armor=0, flying=True,
                    lives_cost=0, immune_to=["stun"], dodge={"scope": "melee_only", "chance": 0.3},
                    death_explosion={"radius": 60}, death_spawn_count=2)
        buff = dict(base, hp_max=160, armor=0.7, magic_armor=0.3, immune_to=["poison"])
        rec.record_state(dict(st, enemies=[buff]))
        self.assertEqual(rec.observed_enemies["runner"]["stats_basis"], "observed")
        rec.record_poll(dict(st, enemies=[base]))
        update_note_from_analysis(rec.analyze(), data_dir=self.notes)
        other = BlackboxRecorder()
        other.record_state(dict(st, enemies=[dict(base, hp_max=120, armor=0.1)]))
        updated, _ = update_note_from_analysis(other.analyze(), data_dir=self.notes)
        seen = updated["observed_enemies"]["runner"]
        self.assertEqual(seen["observed_ranges"], {"hp_max": [80, 160], "armor": [0.1, 0.7], "magic_armor": [0, 0.3]})
        self.assertTrue(set(seen).isdisjoint({"hp_max", "armor", "magic_armor"}))
        self.assertNotIn("immune_to", seen)  # unverified reports cannot establish immunities
        for k in ("flying", "lives_cost", "dodge", "death_explosion", "death_spawn_count"):
            self.assertEqual(seen[k], base[k])

    def test_paths_early_call_window_replacement_and_no_future_data(self):
        a = dict(id=10, template_name="runner", path_index=1)
        b = dict(id=11, template_name="mage", path_index=2)
        c = dict(id=12, template_name="runner", path_index=2)
        rec = BlackboxRecorder()
        st = opening()
        st["waves_peek"] = {"enemies": ["future_wizard"]}
        st["battle"]["next_wave"] = {"enemies": ["future_wizard"]}
        rec.record_state(st)
        st["battle"]["wave_group_number"] = 1
        rec.record_poll(dict(st, enemies=[a, b, c]))
        rec.record_state(dict(st, enemies=[a, b, c]))
        rec.record_events([dict(seq=1, type="wave_start", wave=2, data={"called_early": True})])
        st["battle"]["wave_group_number"] = 2
        rec.record_state(dict(st, enemies=[dict(a, path_index=2), dict(b, id=13), {"template_name": "no_id"}]))
        rec.record_events([dict(seq=2, type="wave_start", wave=3, data={"called_early": True})])
        report = rec.analyze()
        waves = report["observed_waves"]
        self.assertEqual(waves["1"], {"basis": "first_seen", "by_path": {"1": {"runner": 1}, "2": {"mage": 1, "runner": 1}}})
        self.assertEqual(waves["2"]["by_path"], {"2": {"mage": 1}})
        self.assertTrue(waves["2"]["called_early"])
        self.assertTrue(waves["2"]["partial"])
        self.assertNotIn("3", waves)
        self.assertNotIn("future_wizard", json.dumps(report))
        update_note_from_analysis(report, data_dir=self.notes)
        second = BlackboxRecorder()
        second.record_state(opening())
        st["battle"]["wave_group_number"] = 1
        second.record_state(dict(st, enemies=[b]))
        second.record_events([dict(seq=1, type="wave_start", wave=1, data={"called_early": True})])
        self.assertTrue(second.analyze()["observed_waves"]["1"]["called_early"])
        truncated, _ = update_note_from_analysis(second.analyze(), data_dir=self.notes)
        self.assertEqual(truncated["observed_waves"]["1"], waves["1"])
        st["battle"]["wave_group_number"] = 2
        second.record_state(st)
        for _ in range(20):
            saved, path = update_note_from_analysis(second.analyze(), data_dir=self.notes)
        self.assertEqual(saved["observed_waves"]["1"]["by_path"], {"2": {"mage": 1}})
        self.assertEqual(saved["observed_waves"]["2"], waves["2"])
        self.assertEqual(path.read_text(encoding="utf-8").count('"by_path"'), 2)

    def test_native_unrepaired_holder_followup_costs_and_lock_diff(self):
        data = native("kr3", """
local t = spawn("tower_ewok_holder")
t.tower.holder_id = 4
store.level.locked_towers = {"tower_arcane","tower_rock_thrower_2"}
local cold = call("get_state", {tower_details=true})
store.wave_group_number = 5
tick()
store.level.locked_towers = {"tower_rock_thrower_2"}
return _REAL_JSON.encode({cold=cold, hot=call("get_state")})
""")
        rec = BlackboxRecorder()
        rec.record_state(data["cold"])
        data["hot"]["interactables"] = [
            {"kind": "map_mechanic", "template_name": "plant", "pos": {"x": 1, "y": 8}},
            {"kind": "click_enemy", "template_name": "sheep"},
        ]
        rec.record_poll(data["hot"])
        rec.record_state(data["hot"])
        note, _ = update_note_from_analysis(rec.analyze(), data_dir=self.notes)
        mech = note["mechanics"]
        self.assertEqual(mech["initial_locked_towers"], ["tower_arcane", "tower_rock_thrower_2"])
        self.assertEqual(mech["tower_unlocks"], {"tower_arcane": {"wave": 5, "tick": 301}})
        self.assertEqual(mech["interactables"], {"plant": [{"x": 1, "y": 8}]})
        hut = mech["special_towers"]["T4"]
        self.assertEqual(hut["holder"], "tower_ewok_holder")
        self.assertEqual((hut["repair_cost"], hut["hires"][0]["price"], hut["hires"][0]["total_at_capacity"]),
                         (100, 100, 500))
        self.assertNotIn("descriptions", json.dumps(hut))
        late = BlackboxRecorder()
        late.record_state(data["hot"])
        self.assertNotIn("initial_locked_towers", late.mechanics)
        self.assertNotIn("tower_unlocks", late.mechanics)

    def test_three_stars_19_lives_real_first_cooldown_and_failed_action(self):
        # Native first-rank card and purchase receipt. Only the leak and outcome are simulated.
        data = native("kr3", """
local t = spawn("tower_arcane")
t.tower.holder_id = 3
store.player_gold = 1000
store.wave_group_number = 5
local hot = call("get_state")
local cold = call("get_state", {tower_details=true})
local result = call("buy_tower_power", {holder_id=3, power="slumber"})
return _REAL_JSON.encode({cold=cold, result=result, hot=hot})
""")
        self.state["towers"] = data["hot"]["towers"]
        self.state["battle"].update(wave_group_number=5, tick=300, tick_ts=10, gold=1000)
        self.state["enemies"] = [dict(id=37, template_name="runner", path_index=1, nodes_to_goal=10, speed=80)]
        self.client.configure_auto_pause.return_value = {}
        self.state["last_auto_pause"] = dict(reason="leak_danger", tick=300)
        self.session.execute()
        # Verify act requests the card even without an explicit inspect(tower).
        self.client.get_state.reset_mock()
        self.client.get_state.side_effect = lambda **kw: dict(
            self.state, towers=data["cold" if kw.get("tower_details") else "hot"]["towers"],
        )
        self.client.request.side_effect = [
            data["result"],
            BridgeCommandError("INVALID_TERRAIN", "rejected",
                               detail={"receipt": dict(event_seq=1, wave=5, tick=305, tick_ts=10.17)}),
        ]
        result = self.session.act([dict(cmd="buy_tower_power", holder_id=3, power="slumber"),
                                   dict(cmd="cast_ability", ability_id="power_1", x=2, y=4)])
        self.client.get_state.assert_called_once_with(allow_wave_peek=False, tower_details=True, cards_only=True, holder_id=3)
        self.assertEqual(result["failed_step"], 1)
        self.state["battle"].update(lives=19, gold=25, tick=332, tick_ts=11.07,
                                    game_outcome=dict(victory=True, stars=3, lives_left=19))
        self.state.update(event_seq=2, in_battle=False, last_auto_pause=None, enemies=[])
        events = [dict(seq=1, type="wave_start", wave=5, tick=300),
                  dict(seq=2, type="enemy_leaked", wave=5, tick=330, tick_ts=11, data=leak())]
        self.client.get_events.side_effect = lambda since_seq, **kw: {"events": events[since_seq:], "last_seq": 2}
        final = self.session.observe()[0]["attribution"]
        self.assertEqual((final["stars"], final["lives_left"], final["root_causes"]), (3, 19, []))
        rows = {d["kind"]: d for d in final["diagnostics"]}
        self.assertEqual(set(rows), {"LOCAL_LEAK", "FAILED_ACTION_BEFORE_LEAK", "RECENT_FIRST_COOLDOWN_PURCHASE"})
        self.assertEqual(rows["LOCAL_LEAK"]["decision"], 0)
        self.assertEqual(rows["LOCAL_LEAK"]["speed"], 80)
        failed = rows["FAILED_ACTION_BEFORE_LEAK"]
        self.assertEqual((failed["error_code"], failed["action"]), ("INVALID_TERRAIN", 1))
        power = rows["RECENT_FIRST_COOLDOWN_PURCHASE"]
        self.assertEqual((power["power"], power["first_cooldown_sec"], power["action"]), ("slumber", 20, 0))
        self.assertAlmostEqual(power["elapsed_sec"], 1 - 1 / 30, places=2)
        for row in rows.values():
            self.assertEqual((row["basis"], row["wave"], row["tick"], row["seq"]), ("observed", 5, 330, 2))
            self.assertTrue({"cause", "solution", "recommendation"}.isdisjoint(row))
        payload = json.loads(Path(final["run_file"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["analysis"]["diagnostics"], final["diagnostics"])
        history = self.session.inspect(target="notes")["note"]["attempt_history"]
        self.assertEqual(history[0]["diagnostics"], final["diagnostics"])
        self.assertEqual(history[0]["loadout_sig"], payload["analysis"]["loadout"]["sig"])

    def test_perfect_win_intermediate_rally_growth_and_resource_evidence(self):
        frames = []
        self.client.configure_auto_pause.return_value = {}
        for i in range(14):
            st = opening()
            st["paused"] = False
            st["battle"].update(wave_group_number=3, tick=300 + i * 30, tick_ts=10 + i, gold=400 + i)
            st["enemies"] = [dict(id=55, template_name="grunt", path_index=1)]
            st["abilities"][1]["usable"] = False
            st["towers"].append(dict(id=14, holder_id=4, can_rally=True, rally_pos=dict(x=0, y=1)))
            if i >= 12:
                st["heroes"][0]["xp_stalled_sec"] = i
            frames.append(st)
        end = opening()
        end.update(event_seq=1, in_battle=False)
        end["battle"].update(wave_group_number=3, tick=750, tick_ts=25,
                             game_outcome={"stars": 3, "victory": True, "lives_left": 20})
        growth = dict(seq=1, type="hero_level_up", wave=3, tick=301, tick_ts=10.03,
                      data={"hero_id": 501, "old_lv": 3, "lv": 4})
        self.client.get_state.side_effect = [self.state, *frames, end]
        self.client.get_events.side_effect = [{"events": [], "last_seq": 0}, {"events": [growth], "last_seq": 1}]
        digest, _ = self.session.execute(max_seconds=30)
        attr = digest["attribution"]
        self.assertEqual((attr["stars"], attr["lives_left"], attr["root_causes"]), (3, 20, []))
        facts = {d["kind"]: d for d in attr["diagnostics"]}
        self.assertEqual(len(facts), len(attr["diagnostics"]))
        self.assertEqual(set(facts), {"RALLY_OUTSIDE_FIRE", "HERO_LEVEL_UP", "HERO_XP_STALLED",
                                      "ABILITY_READY_WINDOW", "HIGH_GOLD_WINDOW"})
        rally = facts["RALLY_OUTSIDE_FIRE"]
        self.assertEqual((rally["slot"], rally["pos"], rally["checked"]), ("T4", {"x": 0, "y": 1}, ["T30"]))
        self.assertEqual(facts["HERO_LEVEL_UP"]["tick_ts"], 10.03)
        self.assertEqual(facts["HERO_XP_STALLED"]["duration_sec"], 13)
        self.assertEqual(facts["ABILITY_READY_WINDOW"]["ability_id"], "power_1")
        self.assertEqual(facts["HIGH_GOLD_WINDOW"]["min_gold"], 400)
        for kind in ("ABILITY_READY_WINDOW", "HIGH_GOLD_WINDOW"):
            self.assertEqual(facts[kind]["samples"], 14)
            self.assertEqual((facts[kind]["start_tick"], facts[kind]["tick"]), (300, 690))
        self.assertTrue(all(d["basis"] == "observed" and d["wave"] == 3 for d in facts.values()))

    def test_no_inference_across_gaps_cast_spend_recovery_or_covered_rally(self):
        rec = BlackboxRecorder()
        st = opening()
        st["battle"]["wave_group_number"] = 4
        st["enemies"] = [dict(id=3, template_name="grunt")]
        st["heroes"][0].update(is_clone=True, xp_stalled_sec=25)
        st["abilities"] = st["abilities"][:1]
        st["towers"] = [
            dict(holder_id=1, can_rally=True, rally_pos={"x": 0, "y": 70}),
            dict(holder_id=2, attack_range=100, pos={"x": 300, "y": 0}, range_offset={"x": -300}),
        ]
        for i in range(18):
            st["battle"].update(tick=30 * i, tick_ts=i)
            rec.record_state(st)
            if i == 8:
                rec.record_action("cast_ability", {"slot": 1}, ok=True, result={"ability_id": "power_1"})
                rec.record_action("upgrade_tower", {}, ok=True, receipt=dict(gold_before=320, gold_after=150))
        st["battle"].update(tick=3000, tick_ts=100)
        rec.record_state(st)
        st["towers"][1]["blocked"] = True
        rec.record_state(st)  # no operational fire to compare against
        st["heroes"][0].update(is_clone=False, dead=True)
        rec.record_state(st)
        self.assertEqual(rec.analyze()["diagnostics"], [])

    def test_no_phantom_diagnostics_for_late_missing_or_unsettled_receipts(self):
        rec = BlackboxRecorder()
        st = opening()
        st["towers"][1]["card"] = {"template": "tower_archer_1", "powers": {
            "snare": {"first_full_cooldown": True, "stats": {"cooldown_sec": 2}},
            "proc": {"first_full_cooldown": False, "stats": {"cooldown_sec": 20}},
        }}
        rec.record_state(st)
        receipt = dict(tick=299, tick_ts=9.97, event_seq=0)
        for power, rank, settled, ts in (("proc", 1, True, 9.97), ("snare", 2, True, 9.97),
                                         ("snare", 1, False, 9.97), ("snare", 1, True, 8)):
            rec.record_action("buy_tower_power", {"power": power}, ok=True, receipt=dict(receipt, tick_ts=ts),
                              result=dict(new_level=rank, settled=settled, tower=st["towers"][1]))
        rec.record_action("move_hero", {}, ok=False, error_code="INVALID_TERRAIN", receipt=dict(receipt, tick_ts=1))
        rec.record_action("cast_ability", {}, ok=False, error_code="RECEIPT_UNAVAILABLE", result={"settlement": "unknown"})
        rec.record_events([dict(type="enemy_leaked", seq=1, tick=300, tick_ts=10, wave=2, data=leak(armor=0.4))])
        rec.record_action("cast_ability", {}, ok=False, error_code="INVALID_TERRAIN",
                          receipt=dict(tick=300, tick_ts=10, event_seq=1))
        self.assertEqual(rec.analyze()["root_causes"], ["HIGH_ARMOR_LEAK"])
        self.assertEqual(rec.analyze()["diagnostics"], [])
        rec.record_events([dict(type="enemy_leaked", seq=2, tick=800, tick_ts=30, wave=3,
                                data={"template_name": "unknown_lives_drop", "lives_cost": 1})])
        self.assertEqual(rec.analyze()["diagnostics"], [])
