"""Historical classification needs only local JSON and never a bridge or save."""

import unittest

from scripts.standing_orders_baseline import measure
from tests.support.write_guard import install

install()


class Baseline(unittest.TestCase):
    def test_stop_windows_and_both_unblock_id_forms(self):
        def block(tick, clickable=True):
            return {"tick": tick, "type": "tower_blocked", "data": {
                "holder_id": "09", "block_info": {"blocker_id": 71, "clickable": clickable},
            }}

        def action(tick, cmd="click_entity", **params):
            return {"tick": tick, "cmd": cmd, "ok": True, "params": params}

        stops = [{"tick": n, "pause_reason": "tower_blocked"} for n in range(10, 80, 10)]
        stops[2]["other_pause_reasons"] = ["leak_danger"]
        stops[3].update(pause_reason="life_lost", other_pause_reasons=["tower_blocked"])
        stops.extend([{"tick": 80, "pause_reason": "gold_threshold"},
                      {"tick": 90, "pause_reason": "game_outcome"}])
        stats = measure({
            "decisions": stops,
            "events": [block(10), block(20), block(30), block(40), block(50, False), block(60), block(70)],
            "actions": [
                action(15, holder_id="09"), action(20, entity_id=71), action(35, entity_id=71),
                action(55, holder_id="09"), action(62, holder_id="9"), action(72, holder_id="09"),
                action(78, "cast_ability"), action(80, "upgrade_tower"),
            ],
        })
        self.assertEqual(stats["reasons"], {"tower_blocked": 6, "life_lost": 1, "gold_threshold": 1})
        self.assertEqual((stats["decisions"], stats["stops"], stats["actions"], stats["no_actions"]), (9, 8, 8, 1))
        self.assertEqual((stats["pure_purchase"], stats["pure_unblock"], stats["candidates"]), (1, 2, 3))
        self.assertEqual((stats["timed_stops"], stats["pure_unblock_actions"]), (1, 2))
        self.assertEqual((stats["conflicts"], stats["detected"], stats["tower_detected"]), (2, 2, 2))

    def test_failed_or_unmatched_writes_are_not_candidates(self):
        stats = measure({
            "decisions": [{"tick": 1, "pause_reason": "gold_threshold"},
                          {"tick": 4, "pause_reason": "tower_blocked"},
                          {"tick": 8, "pause_reason": "game_outcome"}],
            "actions": [{"cmd": "build_tower", "tick": 2, "ok": False},
                        {"cmd": "click_entity", "tick": 6, "ok": True, "params": {"entity_id": 2}}],
            "events": [],
        })
        self.assertEqual(stats["candidates"], 0)

    def test_rejects_interrupted_runs(self):
        with self.assertRaises(ValueError):
            measure({"decisions": [{"tick": 8, "pause_reason": "tower_blocked"}]})
