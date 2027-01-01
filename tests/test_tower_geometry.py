"""Native centerlines, cold tower inspection and the visible map frame."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from mcp_bridge.session import TacticalSession
from tactics.topology import analyze_tower_topology, analyze_tower_upgrade_ranges
from tactics.visualizer import _collect_world_bounds, _draw_pill_label, render_tactical_map
from tests.support.luajit import GAMES, L02_ROSTER, native


def kr1_stage(level):
    return native("kr1", f"level_paths({level})" + """
local level = require(string.format("data.levels.level%02d_data",store.level_idx))
for _,v in ipairs(level.entities_list) do
    local id = v["tower.holder_id"]
    if id and (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN) then
        local t=spawn(v.template)
        t.pos,t.tower.holder_id=v.pos,id
    end
end
return _REAL_JSON.encode(call("get_state"))
""")


class NativeRoads(unittest.TestCase):
    def test_l10_curves_and_junction(self):
        st = kr1_stage(10)
        paths = st["paths"]
        self.assertEqual([(p["start_node"], len(p["waypoints"])) for p in paths], [(21, 220), (21, 217)])
        topo = analyze_tower_topology(st["towers"], paths)
        self.assertIn("13", topo["choke_holders"])
        self.assertEqual(topo["towers"]["13"]["junction_cells"], 2)
        archers = analyze_tower_topology(st["towers"], paths, default_range=140)["towers"]
        self.assertEqual(archers["10"]["coverage_by_path"], {"1": 52.4, "2": 80.7})
        self.assertEqual(archers["10"]["covered_length"], 133.1)
        self.assertEqual(archers["11"]["covered_length"], 119.5)

    def test_grazing_routes(self):
        for level, slot, radius, expected in (
            (9, "13", 200, [1, 2, 3]), (10, "11", 154, [1, 2]),
            (11, "6", 154, [1, 2, 3, 4]), (12, "1", 140, [1, 2, 3]),
        ):
            with self.subTest(level=level):
                st = kr1_stage(level)
                topo = analyze_tower_topology(st["towers"], st["paths"], default_range=radius)
                self.assertEqual(topo["towers"][slot]["covered_paths"], expected)

    def test_running_polls_only_skip_geometry_in_the_same_battle(self):
        for gid, level in zip(GAMES, (7, 12, 13)):
            with self.subTest(game=gid):
                native(gid, f"level_paths({level})" + """
store.paused=false
local st=call("get_state")
local poll={poll_epoch=st.event_epoch}
assert(not call("get_state",poll).paths)
assert(call("get_state",{poll_epoch=st.event_epoch-1}).paths)
store.paused=true
for i,p in ipairs(call("get_state",poll).paths) do
    assert(p.start_node==P.path_start_node[i])
    assert(#p.waypoints==P:get_end_node(i))
    for j,v in ipairs(p.waypoints) do
        local pt=P.paths[i][1][j]
        assert(v.ni==j and v.x==pt.x and v.y==pt.y)
    end
end
P.path_start_node=nil
assert(call("get_state").paths[1].start_node==1)
return "true"
""")


class TowerInspection(unittest.TestCase):
    def test_rally_order_is_independent_of_entity_order(self):
        tower = dict(holder_id="3", pos=dict(x=0, y=0), attack_range=100, upgrade_options=[dict(range=150)])
        for order in (("T9", "T2"), ("T2", "T9")):
            rallies = {slot: dict(x=50, y=5) for slot in order}
            result = analyze_tower_upgrade_ranges(tower, [], rallies=rallies)
            self.assertEqual(result["rallies_covered"], ["T2", "T9"])
            self.assertEqual(result["upgrade_options"][0]["rallies_covered"], ["T2", "T9"])

    def test_fire_origin_rally_only_manual_and_own_slot(self):
        rallies = {"T09": {"x": 110, "y": 100}, "T2": {"x": 125, "y": 100}}
        tower = dict(holder_id="09", pos=dict(x=0, y=0), rally_range=300,
                     fire_origin=dict(x=100, y=100, range=25))
        self.assertEqual(analyze_tower_upgrade_ranges(tower, [], rallies=rallies)["rallies_covered"], ["T2"])
        self.assertNotIn("rallies_covered", analyze_tower_upgrade_ranges(tower, []))
        for change in (dict(fire_origin=None), dict(manual_target="enemy"), dict(blocked=True), dict(constructing=True)):
            self.assertNotIn("rallies_covered", analyze_tower_upgrade_ranges({**tower, **change}, [], rallies=rallies))

    def test_session_single_and_all_towers(self):
        st = kr1_stage(10)
        by_slot = {t["holder_id"]: t for t in st["towers"]}
        by_slot["9"].update(is_holder=False, can_rally=True, rally_pos=dict(x=484, y=478))
        by_slot["10"]["build_options"] = [
            dict(range=140), dict(range=154), dict(rally_range=300), dict(range=180, manual_target="enemy"),
            dict(range=140, range_offset=dict(x=0, y=20)),
        ]
        by_slot["11"].update(is_holder=False, attack_range=140, upgrade_options=[dict(range=176)])
        with tempfile.TemporaryDirectory() as tmp:
            session = TacticalSession(data_dir=tmp)
            session._client = Mock()
            session._client.get_state.return_value = st
            st["event_seq"] = 0
            session._client.get_events.return_value = {"events": [], "event_epoch": st["event_epoch"]}
            single = session.inspect(target="tower", holder_id="T10")["upgrade_analysis"]
            rows = session.inspect(target="tower")["towers"]
            digest, _ = session.observe()
        self.assertNotIn("coverage_by_path", str(digest))
        self.assertNotIn("rallies_covered", str(digest))
        analyses = {t["holder_id"]: t["upgrade_analysis"] for t in rows}
        self.assertEqual(single, analyses["10"])
        self.assertNotIn("current_coverage_by_path", single)
        self.assertEqual(single["build_options"][0]["coverage_by_path"], {"1": 52.4, "2": 80.7})
        self.assertEqual([o.get("rallies_covered") for o in single["build_options"]],
                         [None, ["T9"], None, None, ["T9"]])
        self.assertEqual(analyses["11"]["current_coverage_by_path"], {"2": 119.5})
        self.assertNotIn("rallies_covered", analyses["11"])
        upgrade = analyses["11"]["upgrade_options"][0]
        self.assertEqual(upgrade["rallies_covered"], ["T9"])
        self.assertEqual(upgrade["coverage_by_path"], {"1": 88.8, "2": 229.4})

    def test_kr3_option_uses_target_offset(self):
        towers = native("kr3", L02_ROSTER + 'return _REAL_JSON.encode(call("get_state",{tower_details=true}).towers)')
        holder = next(t for t in towers if t["build_options"])
        opt = next(o for o in holder["build_options"] if o["target_template"] == "tower_rock_thrower_1")
        self.assertEqual(holder["range_offset"]["y"], 12)
        self.assertEqual(opt["range_offset"]["y"], 10)


class MapFrame(unittest.TestCase):
    def test_visible_frame_keeps_edge_holders_heroes_and_rallies(self):
        st = kr1_stage(3)
        left, right, bottom, top = _collect_world_bounds(st)
        for tower in st["towers"]:
            with self.subTest(holder=tower["holder_id"]):
                self.assertTrue(left + 16 < tower["pos"]["x"] < right - 16)
                self.assertTrue(bottom + 16 < tower["pos"]["y"] < top - 16)
        st["heroes"] = [dict(pos=dict(x=left, y=500), rally_pos=dict(x=right, y=500))]
        st["enemies"] = [dict(pos=dict(x=left - 500, y=500))]
        new_left, new_right, _, _ = _collect_world_bounds(st)
        self.assertTrue(left - 500 < new_left < left)
        self.assertGreater(new_right, right)

    def test_diagonal_spawn_uses_first_visible_node(self):
        st = kr1_stage(6)
        st["battle"]["next_wave"] = dict(ready=True, paths=[3], wave_number=1)
        path = next(p for p in st["paths"] if p["path_index"] == 3)
        entry = next(w for w in path["waypoints"] if w["ni"] >= path["start_node"])
        with tempfile.TemporaryDirectory() as tmp, patch("tactics.visualizer._draw_pill_label", wraps=_draw_pill_label) as labels:
            meta = render_tactical_map(st, Path(tmp) / "map.png")
        x, y = next(c.args[1:3] for c in labels.call_args_list if c.args[3] == "!S3")
        left, right, bottom, top = _collect_world_bounds(st)
        self.assertAlmostEqual(x, meta["width"] / 2 + (entry["x"] - (left + right) / 2) * meta["scale"])
        self.assertAlmostEqual(y, (meta["height"] + 34 - 24) / 2 + ((top + bottom) / 2 - entry["y"]) * meta["scale"])

    def test_visible_bounds_edge_badges_and_scale_bar(self):
        st = kr1_stage(10)
        bounds = _collect_world_bounds(st)
        self.assertGreater(bounds[0], -215)
        self.assertLess(bounds[1], 1231)
        st["enemies"] = [dict(pos=dict(x=-215, y=221))]
        self.assertEqual(_collect_world_bounds(st), bounds)
        st["battle"]["next_wave"] = dict(ready=True, paths=[2], wave_number=1)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "map.png"
            meta = render_tactical_map(st, path)
            self.assertEqual(meta["spawn_labels"], ["S1", "!S2"])
            self.assertGreater(meta["scale"], 0.8)
            with Image.open(path) as im:
                # Find the two tall end ticks in the footer, away from the label.
                right, mid = im.width - 12, im.height - 12
                left = right - round(150 * meta["scale"])
                for x in (left, right):
                    self.assertTrue(all(im.getpixel((x, y))[0] > 200 for y in range(mid - 5, mid + 6)))
                self.assertTrue(all(im.getpixel((x, mid))[0] > 200 for x in range(left, right)))
        for p in st["paths"]:
            del p["start_node"]
        self.assertGreater(_collect_world_bounds(st)[1], 1231)
