"""The exact text the four tools return, key order included, over one scripted battle per game.

Input states are the reviewed bridge replies in tests/snapshots, so no game files are needed. Only the clock,
the data directory and the PNG size are made reproducible. See tests/support/snapshots.py for how to accept a
change.
"""

import asyncio
import difflib
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

from mcp_bridge.server import create_server
from mcp_bridge.session import TacticalSession
from tactics.bridge_client import BridgeCommandError, BridgeConnectionError
from tests.support.snapshots import MAX_DIFF_LINES, SNAPSHOT_DIR

GAMES = ("kr1", "kr2", "kr3")
PAUSE_CONFIG = {"leak_danger_nodes": 30, "leak_critical_nodes": 10, "leak_danger_eta": 5, "leak_critical_eta": 2}


class Clock:
    """Only sleeping takes time."""

    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def reviewed(name):
    return json.loads((SNAPSHOT_DIR / f"{name}.json").read_text(encoding="utf-8"))


def readable(value, indent=0):
    """JSON with line breaks only where a value does not fit on one line."""
    flat = json.dumps(value, ensure_ascii=False)
    if len(flat) + indent <= 118 or not isinstance(value, (dict, list)):
        return flat
    pad = " " * (indent + 1)
    if isinstance(value, dict):
        rows = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {readable(v, indent + 1)}" for k, v in value.items()]
        return "{\n" + ",\n".join(rows) + "\n" + " " * indent + "}"
    return "[\n" + ",\n".join(pad + readable(v, indent + 1) for v in value) + "\n" + " " * indent + "]"


def crowded(state):
    """The same battlefield with the rarer states the bridge can report."""
    st = deepcopy(state)
    built = [t for t in st["towers"] if not t["is_holder"]]
    empty = [t for t in st["towers"] if t["is_holder"]]
    built[0].update(blocked=True, block_info={"template_name": "mod_block", "clickable": True, "required_clicks": 3})
    empty[0].update(holder_id="09", constructing=True)
    empty[1].update(holder_id=None, special_holder=True)
    for option in empty[2]["build_options"]:
        option["affordable"] = False
    built[-1].update(
        fire_origin={"x": built[-1]["pos"]["x"], "y": built[-1]["pos"]["y"] - 40, "range": 150},
        soldiers={"alive": 1, "max": 3},
        special_options=[
            {"action": "tw_buy_soldier", "soldier": "soldier_elf", "price": 100, "affordable": True, "ready": True,
             "soldiers_current": 2, "soldiers_max": 4},
            {"action": "tw_buy_attack", "attack_index": 2, "price": 45, "affordable": False, "ready": False,
             "needs_point": True, "reason": "INSUFFICIENT_GOLD"},
            {"action": "tw_point", "ready": False, "needs_point": True, "cooldown_remaining": 3.5,
             "reason": "ON_COOLDOWN"},
        ],
        power_options=[
            {"power": "poison", "level": 1, "max_level": 3, "price": 250, "affordable": True, "maxed": False},
            {"power": "thorn", "level": 0, "max_level": 3, "price": 9000, "affordable": False, "maxed": False},
            {"power": "done", "level": 3, "max_level": 3, "price": None, "affordable": False, "maxed": True},
        ],
        upgrade_options=[
            {"template": "tower_x", "target_template": "tower_x", "price": 90, "affordable": True, "range": 220},
            {"template": "tower_y", "target_template": "tower_y", "price": 8000, "affordable": False, "range": 320},
            {"template": "tower_z", "price": None, "affordable": False, "rally_range": 180},
        ],
    )
    road = st["paths"][0]["waypoints"]
    base = dict(st["enemies"][0], blocked=False, stunned=False)
    # Pin the reviewed L02 enemy positions by native node rather than sample index.
    nodes = {wp["ni"]: wp for wp in road}
    front, middle, tail = (nodes[i] for i in {
        "kr1": (12, 144, 265), "kr2": (9, 113, 201), "kr3": (9, 105, 185),
    }[st["game"]])
    st["enemies"] = [
        dict(base, id=901, nodes_to_goal=8, armor=0.4, magic_armor=0.39, lives_cost=20, is_boss=True, pos=tail),
        dict(base, id=902, nodes_to_goal=9, armor=0.39, magic_armor=0.4, stunned=True, slow_factor=0.5, pos=tail),
        dict(base, id=903, nodes_to_goal=30, flying=True, blocked=True, is_miniboss=True, pos=middle),
        dict(base, id=904, nodes_to_goal=31, ranged=True, stealth=True, immune_to=["poison", "stun"], pos=middle),
        dict(base, id=905, nodes_to_goal=None, path_index=None, speed=0, pos=road[0]),
        *[dict(base, id=910 + i, nodes_to_goal=40 + i, pos=front) for i in range(6)],
    ]
    hero = st["heroes"][0]
    skills = [
        {"name": "stab", "kind": "passive", "level": 1},
        {"name": "volley", "kind": "active", "level": 2, "ready": False, "cooldown_remaining": 4.2, "cooldown_total": 12,
         "max_level": 3, "params": {"damage": 40}, "desc": "Fires\n a   volley. " * 12},
        {"name": "unlearned", "kind": "active", "level": 0, "unlock_lv": 4},
        {"name": "ultimate", "kind": "ultimate", "level": 0, "ready": True, "controller_name": "ult_controller",
         "cooldown_remaining": 0},
    ]
    st["heroes"] = [
        dict(hero, idle_sec=9.4, state="idle", xp_stalled_sec=13, skills=skills, special_summary="summons",
             combat_profile={"hp_max": 400, "armor": 0.3, "magic_armor": 0, "respawn_sec": 15, "melee_dmg_avg": 20,
                             "ranged_dmg_avg": 9.5, "ranged_range": 180, "can_hit_air": False, "move_speed": 75,
                             "is_flying": True, "can_teleport": True}),
        dict(hero, id=702, is_clone=True, remaining_sec=6, idle_sec=20, pos=road[-1]),
        dict(hero, id=703, dead=True, state=None, revive_remaining_sec=7, hp=0, pos=None),
    ]
    st["abilities"] = [
        {"slot": 1, "id": "power_1", "kind": "spell", "target_mode": "point", "usable": True, "cooldown_remaining": 0,
         "cooldown_total": 80},
        {"slot": 2, "id": "power_2", "kind": "reinforcements", "target_mode": "point", "usable": False,
         "unusable_reason": "ABILITY_COOLDOWN", "cooldown_remaining": 4.5, "cooldown_total": 10,
         "upgrade_class": "reinforcements", "upgrade_level": 1, "upgrade_raw_level": 3},
    ]
    st["interactables"] = [
        {"id": 77, "template_name": "mod_jt_tower", "kind": "tower_unblock", "ready": True, "target_holder_id": "09",
         "required_clicks": 3, "pos": {"x": 1, "y": 2}},
        {"id": 78, "template_name": "plant", "kind": "map_mechanic", "ready": False, "cooldown_remaining": 9},
    ]
    st["battle"].update(
        wave_group_number=7, gold=210, lives=14, tick=4000, tick_ts=133.33, max_upgrade_level=2, hero_enabled=True,
        locked_towers=["tower_mage_4"], mode_name="heroic", lives_max=None,
        next_wave={"ready": True, "wave_number": 8, "paths": [1], "enemies": [{"template": "enemy_x", "seen": False}],
                   "has_flying": True, "countdown_sec": 12.5, "early_call_gold": 30},
        upgrades={"cap": 2, "raw": {"archers": 5, "rain": 3, "thunder": 1, "reinforcements": 3},
                  "effective": {"archers": 2, "rain": 2, "thunder": 1, "reinforcements": 2},
                  "capped": ["archers", "rain", "reinforcements"]},
        tower_families=[{"family": "archer", "allowed": True, "max_tier": 4, "allowed_specializations": ["tower_ranger"],
                         "locked_specializations": ["tower_musketeer"]}, {"family": "mage", "allowed": False}],
    )
    return st


class Battle:
    """A session whose bridge is a dictionary. Every tool call goes through the real MCP server."""

    def __init__(self, gid, data_dir):
        self.data_dir = str(data_dir)
        self.clock = Clock()
        self.card = {t["id"]: t for t in reviewed(f"{gid}_card")}
        self.events, self.log = [], []
        self.session = TacticalSession(data_dir=data_dir, poll_interval=0.1)
        client = self.session._client = Mock()
        client.get_state.side_effect = self.get_state
        client.get_events.side_effect = self.get_events
        client.configure_auto_pause.return_value = {"auto_pause_config": PAUSE_CONFIG}
        self.client = client
        self.mcp, _ = create_server(session=self.session)

    def enter(self, state, epoch=1):
        self.state = deepcopy(state)
        self.state.update(event_epoch=epoch, event_seq=len(self.events), dropped_events=0)

    def get_state(self, allow_wave_peek=False, tower_details=False, holder_id=None, poll_epoch=None, cards_only=False):
        st = deepcopy(self.state)
        for tower in st.get("towers", []) if tower_details else []:
            if card := self.card.get(tower["id"], {}).get("card"):
                tower["card"] = card
        if allow_wave_peek:
            st["waves_peek"] = {"groups": [{"index": 1, "enemies": ["enemy_x"]}]}
        return st

    def get_events(self, since_seq, **_):
        return {"events": [e for e in self.events if e["seq"] > since_seq], "last_seq": len(self.events), "first_seq": 1,
                "event_epoch": self.state["event_epoch"]}

    def push(self, kind, **data):
        battle = self.state["battle"]
        self.events.append({"seq": len(self.events) + 1, "type": kind, "wave": battle["wave_group_number"],
                            "tick": battle["tick"], "tick_ts": battle["tick_ts"], "data": data})
        self.state["event_seq"] = len(self.events)

    def tool(self, name, **args):
        result = asyncio.run(self.mcp.call_tool(name, args))
        text = result.content[0].text.replace(json.dumps(self.data_dir)[1:-1], "<data>")
        payload = json.loads(text)
        # Every byte is recoverable from the reviewed file, whose only liberty is line breaks.
        assert json.dumps(payload, ensure_ascii=False) == text
        if "overlay" in payload:
            payload["overlay"]["bytes"] = 0
        self.log.append({"tool": name, "args": args, "is_error": result.is_error, "images": len(result.content) - 1,
                         "reply": payload})

    def next_stop(self, change):
        self.client.set_paused.side_effect = lambda paused: change()


def leak(**changes):
    return {"enemy_id": 901, "template_name": "enemy_x", "path_index": 1, "lives_cost": 1, "armor": 0, "magic_armor": 0,
            "flying": False, "idle_gold": 0, "ready_abilities": [], **changes}


def play(gid, data_dir):
    idle, busy = reviewed(f"{gid}_idle"), reviewed(f"{gid}_busy")
    b = Battle(gid, data_dir)
    with patch("mcp_bridge.session.time", b.clock), patch("tactics.blackbox.datetime") as started:
        started.now.return_value.strftime.return_value = "20260101T000000Z"

        # Opening
        b.enter(idle)
        first = idle["towers"][0]["holder_id"]
        b.push("battle_start", level_idx=2)
        b.tool("observe")
        for target in ("topology", "tower", "enemies", "loadout", "notes", "blackbox", "waves", "nonsense"):
            b.tool("inspect", target=target)
        b.tool("inspect", target="waves", allow_wave_peek=True)
        b.tool("inspect", target="tower", holder_id="T404")
        receipt = {"tick": 301, "tick_ts": 10.03, "event_seq": 1, "wave": 0, "gold_before": 300, "gold_after": 230}
        b.client.request.side_effect = [
            {"action": "build_tower", "cost": 70, "gold": 230, "settled": True, "receipt": dict(receipt)},
            BridgeCommandError("INVALID_TARGET", "Tower not found", detail={"receipt": dict(receipt)}),
        ]
        b.tool("act", orders=[{"cmd": "build_tower", "holder_id": first, "template": "tower_build_archer"},
                              {"cmd": "sell_tower", "holder_id": "none"}])
        b.client.request.side_effect = lambda cmd, params=None: {"action": cmd, "receipt": dict(receipt)}
        b.tool("act", orders=[{"cmd": "set_rally_point", "holder_id": first, "x": 1, "y": 2},
                              {"cmd": "buy_tower_power", "holder_id": first, "power": "x"}])
        for bad in ([], [{"cmd": "run_lua"}], [{"no": "cmd"}], [{"cmd": "send_next_wave"}] * 21):
            b.tool("act", orders=bad)
        for bad in ({"max_seconds": 0}, {"pause_on": ["nope"]}, {"gold_trigger": -1}, {"hero_low_hp": 1.0},
                    {"leak_danger_nodes": -1}, {"leak_critical_nodes": -1}, {"leak_critical_eta": -1}):
            b.tool("execute", **bad)

        # First wave, stopped by a warning
        def warned():
            b.enter(busy)
            b.push("wave_start", wave=1, called_early=True)
            b.state["last_auto_pause"] = {"reason": "leak_danger", "tick": busy["battle"]["tick"], "detail": {"tier": "warning"}}
            b.state["other_pause_reasons"] = ["wave_start"]
        b.next_stop(warned)
        b.tool("execute", max_seconds=6, pause_on=["leak_danger", "wave_start"], gold_trigger=500, hero_low_hp=0.3)
        b.tool("observe", include_map=True)
        slot = next(t["holder_id"] for t in busy["towers"] if not t["is_holder"])
        b.tool("inspect", target="tower", holder_id=f"T{slot}")
        for target in ("topology", "tower", "enemies", "loadout"):
            b.tool("inspect", target=target)

        # Everything at once
        def mayhem():
            b.enter(crowded(busy))
            b.push("tower_blocked", tower_id=5, holder_id="09", template_name="tower_x", block_info={"clickable": True})
            b.push("hero_level_up", hero_id=hero, template_name="hero_x", old_lv=1, lv=2, is_clone=False)
            b.push("hero_died", hero_id=703, template_name="hero_x")
            b.push("enemy_leaked", **leak(armor=0.4, idle_gold=100))
            b.push("enemy_leaked", **leak(magic_armor=0.4, path_index=None, ready_abilities=["power_1"]))
            b.push("enemy_leaked", **leak(armor=0.39, magic_armor=0.39, idle_gold=99))
            b.push("enemy_leaked", **leak(flying=True, lives_cost=5, template_name="enemy_y"))
            b.push("tower_destroyed", tower_id=6, holder_id="7", template_name="tower_x", spent=300)
            b.state["last_auto_pause"] = {"reason": "life_lost", "tick": 4000}
        hero = busy["heroes"][0]["id"]
        b.next_stop(mayhem)
        b.tool("execute", leak_critical_eta=2.5, include_map=True)
        b.tool("observe")
        b.tool("observe", since_event_seq=6)
        for target in ("topology", "tower", "enemies", "loadout", "notes", "blackbox"):
            b.tool("inspect", target=target)

        # Every way execute() can end early
        b.next_stop(lambda: b.state.update(notification_open=True, paused=False))
        b.tool("execute")
        b.tool("execute")
        b.state["notification_open"] = False
        b.state["gui_hidden"] = True
        b.next_stop(lambda: b.state.update(gui_hidden=False))
        b.tool("execute")
        b.next_stop(lambda: b.state.update(paused=False, last_auto_pause=None))
        b.tool("execute", max_seconds=5)
        # The ESC menu outranks a popup, both as a stop and as a refusal to start
        b.next_stop(lambda: b.state.update(pause_menu_open=True, notification_open=True, paused=False))
        b.tool("execute")
        b.tool("execute")
        b.state.update(pause_menu_open=False, notification_open=False)

        def slot_changed():
            b.state["active_slot_idx"] = 1
        b.next_stop(slot_changed)
        b.tool("execute", max_seconds=1)
        b.tool("execute")
        b.state["active_slot_idx"] = 3

        # Defeat, then a second attempt with another loadout
        def lost():
            b.push("enemy_leaked", **leak(lives_cost=14, template_name="enemy_y"))
            b.state["battle"].update(lives=0, game_outcome={"victory": False, "stars": 0, "lives_left": 0})
            b.state.update(in_battle=False)
        b.next_stop(lost)
        b.tool("execute")
        b.tool("execute")
        b.tool("inspect", target="blackbox")
        b.tool("inspect", target="notes")
        b.events.clear()
        retry = crowded(busy)
        retry["battle"].update(wave_group_number=0, upgrades={"cap": None, "raw": {}, "effective": {"archers": 1}})
        b.enter(retry, epoch=2)
        b.tool("observe")
        b.tool("inspect", target="notes")
        b.tool("inspect", target="loadout")

        # A popup, then a restart from the middle of the attempt
        def answer(cmd, params=None):
            if cmd == "dismiss_notification":
                b.state["notification_open"] = False
                return {"action": cmd, "notification_open": True, "paused": True, "receipt": dict(receipt)}
            b.enter(idle, epoch=3)
            return {"action": cmd, "restarting": True, "deferred": True}
        b.state["notification_open"] = True
        b.client.request.side_effect = answer
        b.tool("act", orders=[{"cmd": "dismiss_notification"}, {"cmd": "restart_level"}], adjustments=["archers first"])
        b.next_stop(lambda: b.enter(busy, epoch=4))
        b.tool("execute")

        # Outside a battle
        outside = {k: v for k, v in idle.items() if k in ("game", "active_slot_idx", "slot_1_protected")}
        b.enter({**outside, "screen": "map", "in_battle": False}, epoch=4)
        b.tool("observe")
        for target in ("topology", "tower", "enemies", "loadout", "notes", "blackbox"):
            b.tool("inspect", target=target)
        b.tool("execute")
        b.client.get_state.side_effect = BridgeConnectionError("game closed")
        b.tool("observe")

    files = {}
    for path in sorted(Path(data_dir).rglob("*.json")):
        text = path.read_text(encoding="utf-8").replace(json.dumps(str(data_dir))[1:-1], "<data>")
        files[path.relative_to(data_dir).as_posix()] = json.loads(text)
    return {"calls": b.log, "files": files}


class TestToolText(unittest.TestCase):
    def test_scripted_battle(self):
        for gid in GAMES:
            with self.subTest(gid=gid), tempfile.TemporaryDirectory() as tmp:
                transcript = play(gid, Path(tmp))
                actual = readable(transcript) + "\n"
                self.assertEqual(json.dumps(json.loads(actual)), json.dumps(transcript))
                name = f"{gid}_tool_text.json"
                if out := os.environ.get("KR_SNAPSHOT_OUT"):
                    Path(out, name).write_text(actual, encoding="utf-8", newline="\n")
                path = SNAPSHOT_DIR / name
                self.assertTrue(path.is_file(), f"No reviewed snapshot {name}")
                expected = path.read_text(encoding="utf-8")
                if actual != expected:
                    diff = list(difflib.unified_diff(expected.splitlines(), actual.splitlines(), "reviewed", "actual",
                                                     lineterm="", n=2))
                    self.fail(f"{name} changed, {len(diff)} diff lines\n" + "\n".join(diff[:MAX_DIFF_LINES]))


if __name__ == "__main__":
    unittest.main()
