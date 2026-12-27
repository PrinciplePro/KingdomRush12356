"""Offline verification suite for Phase 3 (4-tool MCP server, session watchdog, auto-attribution, stdio CLI).

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_phase3.py -v
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_bridge.server import create_server
from mcp_bridge.session import TacticalSession
from tactics.bridge_client import BridgeCommandError


def _make_initial_state() -> dict[str, Any]:
    return {
        "game": "kr3",
        "screen": "game",
        "in_battle": True,
        "active_slot_idx": 3,
        "slot_1_protected": False,
        "paused": True,
        "pause_menu_open": False,
        "notification_open": False,
        "event_seq": 0,
        "last_auto_pause": None,
        "auto_pause_config": {
            "enabled": True,
            "wave_start": True,
            "new_enemy_type": True,
            "leak_danger": True,
            "leak_danger_nodes": 12,
            "max_run_seconds": 0,
            "gold_threshold": 0,
            "hero_low_hp": 0,
            "hero_died": True,
        },
        "battle": {
            "level_idx": 1,
            "level_mode": 1,
            "level_difficulty": 2,
            "wave_group_number": 0,
            "wave_group_total": 6,
            "waves_finished": False,
            "next_wave_group_ready": True,
            "lives": 20,
            "gold": 320,
            "score": 0,
            "tick": 120,
            "tick_ts": 2.0,
            "tick_length": 1 / 60,
            "game_outcome": None,
        },
        "towers": [
            {
                "id": 101,
                "holder_id": "29",
                "template_name": "tower_holder_elven_woods",
                "type": "holder",
                "level": 0,
                "is_holder": True,
                "constructing": False,
                "can_rally": False,
                "pos": {"x": 240.0, "y": 360.0},
                "range_offset": {"x": 0.0, "y": 0.0},
                "build_options": [
                    {
                        "template": "tower_build_barrack",
                        "target_template": "tower_barrack_1",
                        "price": 100,
                        "affordable": True,
                    },
                    {
                        "template": "tower_build_archer",
                        "target_template": "tower_archer_1",
                        "price": 70,
                        "affordable": True,
                    },
                ],
                "upgrade_options": [],
                "power_options": [],
            },
            {
                "id": 102,
                "holder_id": "30",
                "template_name": "tower_archer_1",
                "type": "archer",
                "level": 1,
                "is_holder": False,
                "constructing": False,
                "can_rally": False,
                "attack_range": 170.0,
                "pos": {"x": 520.0, "y": 350.0},
                "range_offset": {"x": 0.0, "y": 0.0},
                "build_options": [],
                "upgrade_options": [
                    {"template": "tower_archer_2", "price": 110, "affordable": True},
                ],
                "power_options": [],
            },
        ],
        "heroes": [
            {
                "id": 501,
                "template_name": "hero_elves_archer",
                "hp": 320.0,
                "hp_max": 320.0,
                "dead": False,
                "level": 1,
                "pos": {"x": 300.0, "y": 400.0},
                "rally_pos": {"x": 300.0, "y": 400.0},
            }
        ],
        "abilities": [
            {
                "id": "power_1",
                "kind": "thunderbolt",
                "slot": 1,
                "target_mode": "point",
                "usable": True,
                "unusable_reason": None,
                "cooldown_remaining": 0.0,
            },
            {
                "id": "power_2",
                "kind": "reinforcements",
                "slot": 2,
                "target_mode": "point",
                "usable": True,
                "unusable_reason": None,
                "cooldown_remaining": 0.0,
            },
        ],
        "enemies": [
            {
                "id": 9001,
                "template_name": "enemy_gnoll_reaver",
                "hp": 110.0,
                "hp_max": 120.0,
                "armor": 0.5,
                "magic_armor": 0.0,
                "flying": False,
                "lives_cost": 1,
                "path_index": 1,
                "nodes_to_goal": 22,
                "speed": 45.0,
                "pos": {"x": 200.0, "y": 400.0},
            }
        ],
        "paths": [
            {
                "path_index": 1,
                "active": True,
                "waypoints": [
                    {"x": 80.0, "y": 400.0},
                    {"x": 240.0, "y": 400.0},
                    {"x": 520.0, "y": 400.0},
                    {"x": 880.0, "y": 400.0},
                ],
            },
            {
                "path_index": 2,
                "active": True,
                "waypoints": [
                    {"x": 80.0, "y": 240.0},
                    {"x": 240.0, "y": 380.0},
                    {"x": 520.0, "y": 400.0},
                    {"x": 880.0, "y": 400.0},
                ],
            },
        ],
    }


class _MockBridgeServer:
    """In-process loopback TCP NDJSON server mimicking KR3 bridge 0.3.0-phase2."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = _make_initial_state()
        self.events: list[dict[str, Any]] = []
        self.next_seq: int = 1
        self.received_cmds: list[tuple[str, dict[str, Any]]] = []
        self.unpause_behavior: str = "auto_pause"  # auto_pause | defeat | never_pause | esc_menu | notification
        self.dismiss_polls_remaining: int = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _push_event(self, ev_type: str, data: dict[str, Any]) -> None:
        seq = self.next_seq
        self.next_seq += 1
        self.events.append(
            {
                "seq": seq,
                "type": ev_type,
                "tick": self.state["battle"]["tick"],
                "tick_ts": self.state["battle"]["tick_ts"],
                "wave": self.state["battle"]["wave_group_number"],
                "data": data,
            }
        )
        self.state["event_seq"] = seq

    def _handle_req(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("id")
        cmd = req.get("cmd")
        params = req.get("params") or {}
        with self._lock:
            self.received_cmds.append((str(cmd), dict(params)))

            if cmd == "ping":
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "game": "kr3",
                        "version": "kr3-desktop-6.4.46",
                        "bridge_version": "0.3.0-phase2",
                        "host": "127.0.0.1",
                        "port": self.port,
                        "screen": self.state["screen"],
                        "active_slot_idx": 3,
                        "slot_1_protected": False,
                    },
                }

            if cmd == "get_state":
                if self.dismiss_polls_remaining > 0:
                    self.dismiss_polls_remaining -= 1
                    if self.dismiss_polls_remaining == 0:
                        self.state["notification_open"] = False
                snap = json.loads(json.dumps(self.state))
                if params.get("allow_wave_peek"):
                    snap["waves_peek"] = [{"wave": 1, "enemies": ["enemy_gnoll_reaver"]}]
                return {"id": req_id, "ok": True, "data": snap}

            if cmd == "get_events":
                since = int(params.get("since_seq") or 0)
                limit = int(params.get("limit") or 100)
                evs = [e for e in self.events if e["seq"] > since][:limit]
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "events": evs,
                        "last_seq": self.next_seq - 1,
                        "dropped": 0,
                    },
                }

            if cmd == "configure_auto_pause":
                cfg = self.state["auto_pause_config"]
                for k, v in params.items():
                    if k == "clear_last" and v:
                        self.state["last_auto_pause"] = None
                    else:
                        cfg[k] = v
                return {"id": req_id, "ok": True, "data": {"auto_pause_config": dict(cfg)}}

            if cmd == "set_paused":
                paused = bool(params.get("paused"))
                self.state["paused"] = paused
                if not paused:
                    mode = self.unpause_behavior
                    if mode == "auto_pause":
                        self.state["battle"]["tick"] += 60
                        self.state["battle"]["tick_ts"] += 1.0
                        self.state["battle"]["wave_group_number"] = 1
                        self._push_event("wave_start", {"wave": 1, "gold": self.state["battle"]["gold"]})
                        self.state["paused"] = True
                        self.state["last_auto_pause"] = {
                            "reason": "wave_start",
                            "detail": {"wave": 1},
                            "tick": self.state["battle"]["tick"],
                            "tick_ts": self.state["battle"]["tick_ts"],
                            "wave": 1,
                        }
                    elif mode == "defeat":
                        self.state["battle"]["tick"] += 120
                        self.state["battle"]["tick_ts"] += 2.0
                        self.state["battle"]["wave_group_number"] = 2
                        self.state["battle"]["gold"] = 180
                        self.state["battle"]["lives"] = 0
                        self._push_event(
                            "enemy_leaked",
                            {
                                "template_name": "enemy_gnoll_burner",
                                "lives_cost": 20,
                                "path_index": 1,
                                "armor": 0.6,
                                "magic_armor": 0.0,
                                "flying": False,
                                "idle_gold": 180,
                                "ready_abilities": ["power_1"],
                            },
                        )
                        outcome = {"victory": False, "stars": 0, "lives_left": 0}
                        self.state["battle"]["game_outcome"] = outcome
                        self.state["in_battle"] = False
                        self._push_event("game_outcome", {"outcome": outcome})
                    elif mode == "esc_menu":
                        self.state["pause_menu_open"] = True
                    elif mode == "notification":
                        self.state["notification_open"] = True
                    elif mode == "never_pause":
                        self.state["paused"] = False
                return {"id": req_id, "ok": True, "data": {"paused": self.state["paused"]}}

            if cmd == "build_tower":
                hid = str(params.get("holder_id"))
                tmpl = params.get("template")
                for t in self.state["towers"]:
                    if str(t.get("holder_id")) == hid:
                        if not t.get("is_holder"):
                            return {
                                "id": req_id,
                                "ok": False,
                                "error": {"code": "INVALID_TARGET", "message": "Already built"},
                            }
                        cost = 100 if tmpl == "tower_build_barrack" else 70
                        if self.state["battle"]["gold"] < cost:
                            return {
                                "id": req_id,
                                "ok": False,
                                "error": {"code": "INSUFFICIENT_GOLD", "message": "Not enough gold"},
                            }
                        self.state["battle"]["gold"] -= cost
                        t["is_holder"] = False
                        t["type"] = "barrack" if "barrack" in str(tmpl) else "archer"
                        t["level"] = 1
                        t["template_name"] = "tower_barrack_1" if "barrack" in str(tmpl) else "tower_archer_1"
                        t["can_rally"] = t["type"] == "barrack"
                        t["rally_pos"] = {"x": 240.0, "y": 400.0}
                        t["rally_range"] = 120.0
                        t["build_options"] = []
                        return {
                            "id": req_id,
                            "ok": True,
                            "data": {"action": "build_tower", "cost": cost, "gold": self.state["battle"]["gold"]},
                        }
                return {"id": req_id, "ok": False, "error": {"code": "INVALID_TARGET", "message": "Holder not found"}}

            if cmd == "set_rally_point":
                x = float(params.get("x", 0.0))
                y = float(params.get("y", 0.0))
                if abs(x - 240.0) > 200.0 or abs(y - 360.0) > 200.0:
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "OUT_OF_RANGE", "message": "Rally point outside range"},
                    }
                for t in self.state["towers"]:
                    if str(t.get("holder_id")) == str(params.get("holder_id")):
                        t["rally_pos"] = {"x": x, "y": y}
                        return {"id": req_id, "ok": True, "data": {"action": "set_rally_point", "rally_pos": {"x": x, "y": y}}}
                return {"id": req_id, "ok": False, "error": {"code": "INVALID_TARGET", "message": "Tower not found"}}

            if cmd == "dismiss_notification":
                if not self.state["notification_open"]:
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "NO_NOTIFICATION_OPEN", "message": "No notification open"},
                    }
                self.dismiss_polls_remaining = 2
                self.state["paused"] = bool(params.get("keep_paused", True))
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "action": "dismiss_notification",
                        "dismissing": True,
                        "notification_open": True,
                        "paused": self.state["paused"],
                    },
                }

            if cmd == "restart_level":
                self.state = _make_initial_state()
                self.state["battle"]["tick"] = 5
                self.state["battle"]["tick_ts"] = 0.08
                self.events.clear()
                self.next_seq = 1
                return {"id": req_id, "ok": True, "data": {"action": "restart_level", "restarting": True, "deferred": True}}

            return {
                "id": req_id,
                "ok": False,
                "error": {"code": "UNKNOWN_COMMAND", "message": f"Unknown cmd: {cmd}"},
            }

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.2)
        buf = bytearray()
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.index(b"\n")
                    line = bytes(buf[:idx]).decode("utf-8").strip()
                    del buf[: idx + 1]
                    if not line:
                        continue
                    req = json.loads(line)
                    resp = self._handle_req(req)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        finally:
            try:
                conn.close()
            except OSError:
                pass


class TestPhase3MCPBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = _MockBridgeServer()
        self.tmp = tempfile.TemporaryDirectory()
        self.sandbox = Path(self.tmp.name)
        self.mcp, self.sess = create_server(host="127.0.0.1", port=self.mock.port, data_dir=self.sandbox)
        self.sess.poll_interval = 0.02

    def tearDown(self) -> None:
        self.sess.close()
        self.mock.close()
        self.tmp.cleanup()

    def _call(self, name: str, args: dict[str, Any]):
        return asyncio.run(self.mcp.call_tool(name, args))

    def test_exact_four_tool_surface(self) -> None:
        tools = asyncio.run(self.mcp.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(names, {"observe", "inspect", "act", "execute"})
        self.assertNotIn("run_lua", names)

    def test_observe_text_only_and_multimodal_map(self) -> None:
        r_text = self._call("observe", {"include_map": False})
        self.assertFalse(r_text.is_error)
        self.assertEqual(len(r_text.content), 1)
        data = json.loads(r_text.content[0].text)
        self.assertTrue(data["in_battle"])
        self.assertEqual(data["battle"]["gold"], 320)
        self.assertIsInstance(data["heroes"], list)
        self.assertIsInstance(data["abilities"], list)

        r_map = self._call("observe", {"include_map": True})
        self.assertFalse(r_map.is_error)
        self.assertEqual(len(r_map.content), 2)
        text_block, img_block = r_map.content[0], r_map.content[1]
        self.assertEqual(text_block.type, "text")
        self.assertEqual(img_block.type, "image")
        self.assertEqual(img_block.mime_type, "image/png")
        # Ensure zero base64 image data leaked into JSON text
        self.assertNotIn("iVBOR", text_block.text)
        self.assertNotIn("data:image", text_block.text)

        overlay_file = self.sandbox / "KR3 Origins" / "latest_overlay.png"
        self.assertTrue(overlay_file.is_file())
        with PILImage.open(overlay_file) as im:
            self.assertLessEqual(max(im.size), 1024)

    def test_inspect_targets_and_wave_peek_gate(self) -> None:
        r_denied = self._call("inspect", {"target": "waves", "allow_wave_peek": False})
        self.assertTrue(r_denied.is_error)
        err = json.loads(r_denied.content[0].text)["error"]
        self.assertEqual(err["code"], "WAVE_PEEK_DISABLED")

        r_waves = self._call("inspect", {"target": "waves", "allow_wave_peek": True})
        self.assertFalse(r_waves.is_error)
        waves_data = json.loads(r_waves.content[0].text)
        self.assertEqual(len(waves_data["waves_peek"]), 1)

        r_topo = self._call("inspect", {"target": "topology"})
        self.assertFalse(r_topo.is_error)
        topo_data = json.loads(r_topo.content[0].text)
        self.assertIn("29", topo_data["topology"]["choke_holders"])

        r_tower = self._call("inspect", {"target": "tower", "holder_id": "29"})
        self.assertFalse(r_tower.is_error)
        self.assertEqual(json.loads(r_tower.content[0].text)["tower"]["holder_id"], "29")

        r_missing = self._call("inspect", {"target": "tower", "holder_id": "999"})
        self.assertTrue(r_missing.is_error)
        self.assertEqual(json.loads(r_missing.content[0].text)["error"]["code"], "INVALID_TARGET")

        r_bb = self._call("inspect", {"target": "blackbox"})
        self.assertFalse(r_bb.is_error)
        self.assertIn("analysis", json.loads(r_bb.content[0].text))

        r_bad = self._call("inspect", {"target": "invalid_xyz"})
        self.assertTrue(r_bad.is_error)
        self.assertEqual(json.loads(r_bad.content[0].text)["error"]["code"], "INVALID_INSPECT_TARGET")

    def test_act_allowlist_batch_fail_fast_and_restart_persists_notes(self) -> None:
        # 1. Strict semantic allowlist blocks arbitrary commands before touching bridge
        before_count = len(self.mock.received_cmds)
        r_bad = self._call("act", {"orders": [{"cmd": "run_lua", "code": "os.exit()"}]})
        self.assertTrue(r_bad.is_error)
        self.assertEqual(json.loads(r_bad.content[0].text)["error"]["code"], "DISALLOWED_COMMAND")
        self.assertEqual(len(self.mock.received_cmds), before_count)

        # 2. Prime recorder via observe() then run valid 3-order batch
        self._call("observe", {})
        r_ok = self._call(
            "act",
            {
                "orders": [
                    {"cmd": "set_paused", "paused": True},
                    {"cmd": "build_tower", "holder_id": "29", "template": "tower_build_barrack"},
                    {"cmd": "set_rally_point", "holder_id": "29", "x": 250.0, "y": 400.0},
                ]
            },
        )
        self.assertFalse(r_ok.is_error)
        ok_data = json.loads(r_ok.content[0].text)
        self.assertEqual(ok_data["executed_count"], 3)
        self.assertEqual(ok_data["gold"], 220)

        # 3. Fail-Fast mid-batch: step 0 succeeds, step 1 fails, step 2 never runs
        r_fail = self._call(
            "act",
            {
                "orders": [
                    {"cmd": "set_paused", "paused": True},
                    {"cmd": "set_rally_point", "holder_id": "29", "x": 9999.0, "y": 9999.0},
                    {"cmd": "build_tower", "holder_id": "29", "template": "tower_build_archer"},
                ]
            },
        )
        self.assertTrue(r_fail.is_error)
        fail_data = json.loads(r_fail.content[0].text)
        self.assertEqual(fail_data["executed_count"], 1)
        self.assertEqual(fail_data["failed_step"], 1)
        self.assertEqual(fail_data["error"]["code"], "OUT_OF_RANGE")
        self.assertEqual(fail_data["gold"], 220)

        # 4. restart_level finalizes prior run blackbox & updates dimension-isolated notes
        r_rst = self._call(
            "act",
            {
                "orders": [{"cmd": "restart_level"}],
                "adjustments": ["Moved barrack forward to cover choke"],
            },
        )
        self.assertFalse(r_rst.is_error)
        rst_data = json.loads(r_rst.content[0].text)
        self.assertEqual(rst_data["gold"], 320)
        self.assertEqual(rst_data["wave"], 0)
        prev_attr = rst_data["results"][0]["previous_run_attribution"]
        self.assertTrue(Path(prev_attr["run_file"]).is_file())
        self.assertTrue(Path(prev_attr["note_file"]).is_file())

        r_notes = self._call("inspect", {"target": "notes"})
        self.assertFalse(r_notes.is_error)
        note_obj = json.loads(r_notes.content[0].text)["note"]
        self.assertEqual(note_obj["attempts_count"], 1)
        self.assertIn("Moved barrack forward to cover choke", note_obj["attempt_history"][0]["adjustments"])

    def test_execute_auto_pause_returns_digest_events_and_map(self) -> None:
        self.mock.unpause_behavior = "auto_pause"
        res = self._call(
            "execute",
            {
                "max_seconds": 4.5,
                "pause_on": ["wave_start", "leak_danger"],
                "gold_trigger": 150,
                "include_map": True,
            },
        )
        self.assertFalse(res.is_error)
        self.assertEqual(len(res.content), 2)
        payload = json.loads(res.content[0].text)
        self.assertEqual(payload["stop_reason"], "wave_start")
        self.assertEqual(payload["battle"]["wave"], "1/6")
        self.assertEqual(len(payload["new_events"]), 1)
        self.assertEqual(payload["new_events"][0]["type"], "wave_start")
        self.assertEqual(res.content[1].mime_type, "image/png")

        # Verify configure_auto_pause params forwarded accurately
        cfg_calls = [p for c, p in self.mock.received_cmds if c == "configure_auto_pause"]
        self.assertTrue(cfg_calls)
        last_cfg = cfg_calls[-1]
        self.assertEqual(last_cfg["max_run_seconds"], 4.5)
        self.assertEqual(last_cfg["gold_threshold"], 150.0)
        self.assertTrue(last_cfg["wave_start"])
        self.assertTrue(last_cfg["leak_danger"])
        self.assertFalse(last_cfg["hero_died"])

        # Subsequent observe() must not duplicate already-delivered events
        r_next = self._call("observe", {})
        next_payload = json.loads(r_next.content[0].text)
        self.assertEqual(next_payload["new_events"], [])

    def test_execute_outcome_triggers_auto_attribution_and_notes(self) -> None:
        self.mock.unpause_behavior = "defeat"
        res = self._call("execute", {"max_seconds": 5.0})
        self.assertFalse(res.is_error)
        payload = json.loads(res.content[0].text)
        self.assertEqual(payload["stop_reason"], "game_outcome")
        attr = payload["attribution"]
        self.assertEqual(attr["outcome"], "defeat")
        self.assertEqual(attr["total_lives_lost"], 20)
        self.assertIn("HIGH_ARMOR_LEAK", attr["root_causes"])
        self.assertIn("IDLE_GOLD_AT_LEAK", attr["root_causes"])
        self.assertIn("UNUSED_ABILITIES_AT_LEAK", attr["root_causes"])
        self.assertTrue(Path(attr["run_file"]).is_file())
        self.assertTrue(Path(attr["note_file"]).is_file())
        self.assertTrue(str(attr["note_file"]).endswith("kr3_L01_m1_d2.json"))

    def test_execute_watchdog_timeout_and_esc_menu_guard(self) -> None:
        # Watchdog timeout must fail fast and send best-effort set_paused(True)
        self.mock.unpause_behavior = "never_pause"
        with self.assertRaises(BridgeCommandError) as ctx:
            self.sess.execute(max_seconds=5.0, watchdog_override=0.2)
        self.assertEqual(ctx.exception.code, "WATCHDOG_TIMEOUT")
        self.assertTrue(self.mock.state["paused"])

        # ESC pause menu opening mid-execute must fail fast with PAUSE_MENU_OPEN
        self.mock.unpause_behavior = "esc_menu"
        res = self._call("execute", {"max_seconds": 3.0})
        self.assertTrue(res.is_error)
        self.assertEqual(json.loads(res.content[0].text)["error"]["code"], "PAUSE_MENU_OPEN")

    def test_notification_popup_blocks_execute_and_dismiss_notification_recovers(self) -> None:
        self.mock.state["notification_open"] = True

        r_obs = self._call("observe", {})
        self.assertFalse(r_obs.is_error)
        self.assertTrue(json.loads(r_obs.content[0].text)["notification_open"])

        r_exec_blocked = self._call("execute", {"max_seconds": 3.0})
        self.assertTrue(r_exec_blocked.is_error)
        self.assertEqual(json.loads(r_exec_blocked.content[0].text)["error"]["code"], "NOTIFICATION_OPEN")

        r_dismiss = self._call("act", {"orders": [{"cmd": "dismiss_notification"}]})
        self.assertFalse(r_dismiss.is_error)
        dismiss_data = json.loads(r_dismiss.content[0].text)
        self.assertFalse(dismiss_data["notification_open"])
        self.assertFalse(dismiss_data["results"][0]["data"]["notification_open"])
        self.assertTrue(dismiss_data["paused"])

        self.mock.unpause_behavior = "auto_pause"
        r_exec_ok = self._call("execute", {"max_seconds": 3.0})
        self.assertFalse(r_exec_ok.is_error)
        self.assertEqual(json.loads(r_exec_ok.content[0].text)["stop_reason"], "wave_start")

        r_dismiss_again = self._call("act", {"orders": [{"cmd": "dismiss_notification"}]})
        self.assertTrue(r_dismiss_again.is_error)
        self.assertEqual(json.loads(r_dismiss_again.content[0].text)["error"]["code"], "NO_NOTIFICATION_OPEN")

    def test_stdio_server_cli_initialize_and_tools_list(self) -> None:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mcp_bridge.server",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.mock.port),
                "--data-dir",
                str(self.sandbox),
            ],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            init_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "phase3-unit-test", "version": "0.1"},
                },
            }
            proc.stdin.write(json.dumps(init_req) + "\n")
            proc.stdin.flush()
            init_line = proc.stdout.readline()
            init_resp = json.loads(init_line)
            self.assertEqual(init_resp["id"], 1)
            self.assertIn("result", init_resp)

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "observe", "arguments": {"include_map": False}},
                    }
                )
                + "\n"
            )
            proc.stdin.flush()

            tools_resp = json.loads(proc.stdout.readline())
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertEqual(tool_names, {"observe", "inspect", "act", "execute"})

            obs_resp = json.loads(proc.stdout.readline())
            self.assertFalse(obs_resp["result"]["isError"])
            obs_payload = json.loads(obs_resp["result"]["content"][0]["text"])
            self.assertEqual(obs_payload["battle"]["gold"], 320)
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
