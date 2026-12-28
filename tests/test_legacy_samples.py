"""Real notes and runs from before schema 2, recorded on KR1 L04 (two attempts) and L05 (one).

The files in fixtures/legacy are copies. Every test works on another copy in a temporary directory.
"""

import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from mcp_bridge.session import TacticalSession
from tactics.blackbox import BlackboxRecorder
from tactics.notes import load_note
from tests.support.bridge import make_initial_state

SAMPLES = Path(__file__).resolve().parent / "fixtures" / "legacy"
RUNS = ("kr1_L04_m1_d3_20261227T055630Z", "kr1_L04_m1_d3_20261227T060313Z", "kr1_L05_m1_d3_20261227T071930Z")
AGGREGATES = ("observed_enemies", "observed_waves", "leak_facts")


def read(name):
    return json.loads((SAMPLES / f"{name}.json").read_text(encoding="utf-8"))


class LegacyNotes(unittest.TestCase):
    def open(self, level):
        """A fresh battle on that stage whose notes directory holds the old file."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        session = TacticalSession(data_dir=tmp.name, poll_interval=0)
        notes = Path(tmp.name) / "KR1" / "notes"
        notes.mkdir(parents=True)
        path = Path(shutil.copyfile(SAMPLES / f"note_kr1_L{level:02d}_m1_d3.json", notes / f"kr1_L{level:02d}_m1_d3.json"))
        self.state = make_initial_state()
        self.state["game"] = "kr1"
        self.state["battle"].update(level_idx=level, level_difficulty=3)
        self.state["heroes"] = [dict(self.state["heroes"][0], template_name="hero_gerald")]
        session._client = Mock()
        session._client.get_state.side_effect = lambda **kw: deepcopy(self.state)
        session._client.get_events.return_value = {"events": [], "last_seq": 0}
        return session, path, read(f"note_kr1_L{level:02d}_m1_d3")

    def test_reading_moves_old_totals_aside_and_leaves_the_file_alone(self):
        for level, attempts in ((4, 2), (5, 1)):
            with self.subTest(level=level):
                session, path, old = self.open(level)
                before = path.read_bytes()
                digest, _ = session.observe()
                note = session.inspect(target="notes")["note"]
                self.assertNotIn("note_error", digest)
                self.assertEqual(digest["stage_notes"],
                                 {"attempts_count": attempts, "best_stars": 3, "top_leak_facts": []})
                self.assertEqual(note["legacy"], {field: old[field] for field in AGGREGATES})
                self.assertEqual((note["observed_enemies"], note["observed_waves"], note["leak_facts"]), ({}, {}, []))
                loaded = load_note("kr1", level, 1, 3, data_dir=path.parent)
                self.assertEqual(loaded["attempt_history"], old["attempt_history"])
                self.assertEqual(path.read_bytes(), before)

    def test_l04_without_a_loadout_stays_silent_and_l05_compares_it(self):
        session, _, _ = self.open(4)
        shown = session.inspect(target="notes")
        self.assertNotIn("loadout_changed", shown)
        self.assertEqual(shown["note"]["other_loadouts"]["unassigned"],
                         {"attempts": 2, "recorded_leaks": 0, "missing_summaries": 2})

        session, _, old = self.open(5)
        changed = session.inspect(target="notes")["loadout_changed"]
        self.assertEqual(changed["previous_sig"], old["last_loadout"]["sig"])
        # Same hero, but this battle reports no star upgrades.
        self.assertTrue(changed["changes"][0].startswith("upgrades: "), changed)

        session, _, old = self.open(5)
        self.state["battle"]["upgrades"] = {"effective": old["last_loadout"]["upgrades"]}
        shown = session.inspect(target="notes")
        self.assertNotIn("loadout_changed", shown)
        self.assertEqual(shown["note"]["attempt_history"], old["attempt_history"])

    def test_next_attempt_upgrades_the_file_without_losing_history(self):
        for level, attempts in ((4, 2), (5, 1)):
            with self.subTest(level=level):
                session, path, old = self.open(level)
                session.observe()
                self.state["in_battle"] = False
                self.state["battle"]["game_outcome"] = {"victory": True, "stars": 1, "lives_left": 6}
                final = session.observe()[0]["attribution"]
                self.assertEqual(final["attempt_id"], attempts + 1)
                saved = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((saved["schema_version"], saved["attempts_count"], saved["best_stars"]),
                                 (2, attempts + 1, 3))
                self.assertEqual(saved["attempt_history"][:-1], old["attempt_history"])
                self.assertEqual(saved["legacy"], {field: old[field] for field in AGGREGATES})
                self.assertEqual(load_note("kr1", level, 1, 3, data_dir=path.parent), saved)


class LegacyRuns(unittest.TestCase):
    def test_old_events_still_give_the_recorded_attribution(self):
        for name in RUNS:
            with self.subTest(name):
                run = read(name)
                self.assertEqual(set(run), {"analysis", "actions", "events"})
                old = run["analysis"]
                self.assertGreater(old["total_lives_lost"], 0)
                recorder = BlackboxRecorder(**old["key"])
                self.assertEqual(recorder.record_events(deepcopy(run["events"])), len(run["events"]))
                new = recorder.analyze()
                for field in ("key", "outcome", "stars", "total_lives_lost", "total_leak_events", "leaks_by_wave",
                              "leaks_by_path", "leaks_by_enemy", "hero_deaths", "tower_blocks", "tower_destructions",
                              "resource_waste", "root_causes"):
                    self.assertEqual(new[field], old[field], field)
                for then, now in zip(old["leak_events"], new["leak_events"], strict=True):
                    self.assertEqual({k: now[k] for k in then if k != "towers_at_leak"},
                                     {k: v for k, v in then.items() if k != "towers_at_leak"})

    def test_unfinished_old_run_is_in_progress(self):
        self.assertEqual([read(n)["analysis"]["outcome"] for n in RUNS], ["in_progress", "victory", "victory"])


if __name__ == "__main__":
    unittest.main()
