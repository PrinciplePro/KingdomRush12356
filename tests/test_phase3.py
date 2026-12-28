"""Offline verification suite for Phase 3 (4-tool MCP server, session watchdog, auto-attribution, stdio CLI).

Run:
    .venv\\Scripts\\python.exe -m unittest tests\\test_phase3.py -v
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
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
from tests.support.bridge import MockBridgeServer


class TestPhase3MCPBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.mock = MockBridgeServer()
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
