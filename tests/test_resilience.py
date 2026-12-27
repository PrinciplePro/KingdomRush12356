"""Failure paths outside a normal launch, battle and settlement. No live game or save access."""

import asyncio
import json
import re
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mcp_bridge.server import create_server
from mcp_bridge.session import REPO_ROOT, TacticalSession
from scripts import smoke_phase1b, smoke_phase3
from tactics import notes
from tactics.bridge_client import BridgeCommandError, BridgeConnectionError, BridgeProtocolError, KRBridgeClient
from tests.test_batch2 import COMMON_DIR, _CallbackBridgeServer, _run_native
from tests.test_batch3a import _BATTLE
from tests.test_phase3 import _make_initial_state, _MockBridgeServer

KEY = {"game_id": "kr3", "level_idx": 1, "level_mode": 1, "level_difficulty": 2}
BUILD = {"cmd": "build_tower", "holder_id": "29", "template": "tower_build_archer"}
CURRENT_BRIDGE = re.search(
    r'BRIDGE_VERSION = "([^"]+)"', (COMMON_DIR / "bridge_core.lua").read_text(encoding="utf-8"),
).group(1)


class TestDofileFallback(unittest.TestCase):
    def test_tower_cards_and_power_purchase_without_common_dir_on_lua_path(self):
        body = """
local names = {}
for name,e in pairs(E.entities) do
    if e.tower and e.powers and e.tower.type then names[#names+1] = name end
end
table.sort(names)
store.player_gold = 100000
local bought
for i,name in ipairs(names) do
    spawn(name).tower.holder_id = i
    local t = call("get_state", {tower_details=true, holder_id=i}).towers[i]
    for _,opt in ipairs(t.power_options or {}) do
        if not bought and opt.affordable then
            assert(t.card.powers[opt.power], name)
            local r = call("buy_tower_power", {holder_id=i, power=opt.power})
            assert(r.new_level == 1, _REAL_JSON.encode(r))
            bought = {name=name, power=opt.power, card=t.card}
        end
    end
end
assert(bought, "no purchasable power")
return _REAL_JSON.encode(bought)
"""
        strip = f'package.path = package.path:gsub("{COMMON_DIR.as_posix()}/%?%.lua;", "")\n'.replace("-", "%-")
        for gid in ("kr1", "kr2", "kr3"):
            with self.subTest(gid=gid):
                expected = _run_native(gid, _BATTLE + body)
                guard = 'assert(not pcall(require, "bridge_core"), "fallback not exercised")\n'
                self.assertEqual(_run_native(gid, strip + guard + _BATTLE + body), expected)


class SessionCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = TacticalSession(data_dir=tmp.name, poll_interval=0)
        self.client = self.session._client = Mock()
        self.state = _make_initial_state()
        self.state["event_epoch"] = 1
        self.events = []
        self.client.get_state.side_effect = lambda **kw: json.loads(json.dumps(self.state))
        self.client.get_events.side_effect = lambda since_seq, **kw: {
            "events": [e for e in self.events if e["seq"] > since_seq],
            "last_seq": len(self.events), "first_seq": 1, "event_epoch": self.state["event_epoch"],
        }
        self.client.request.side_effect = lambda cmd, params=None: {"receipt": {"gold_before": 320, "gold_after": 250}}
        self.client.configure_auto_pause.return_value = {}

    def push(self, kind, wave=1, **data):
        self.events.append({"seq": len(self.events) + 1, "type": kind, "wave": wave, "tick": 130, "data": data})
        self.state["event_seq"] = len(self.events)

    def restart(self):
        self.state["event_epoch"] += 1
        self.state["event_seq"] = 0
        self.events.clear()

    def leave(self):
        self.state = {k: v for k, v in self.state.items() if k != "battle"}
        self.state.update(in_battle=False, screen="map", event_seq=0)
        self.events.clear()

    def finish(self):
        self.state["battle"]["game_outcome"] = {"victory": True, "stars": 3, "lives_left": 20}
        self.state["in_battle"] = False

    def lose_game(self):
        self.client.get_state.side_effect = BridgeConnectionError("game exited")

    def runs(self):
        return sorted(self.session._base_data_dir.rglob("runs/*"))

    def notes(self):
        return sorted(self.session._base_data_dir.rglob("notes/*"))

    def unsettled(self):
        """The only run on disk. It never counts as a stage attempt."""
        run, = self.runs()
        self.assertEqual(self.notes(), [])
        payload = json.loads(run.read_text(encoding="utf-8"))
        self.assertEqual(payload["analysis"]["outcome"], "in_progress")
        self.assertEqual(set(payload), {"analysis", "actions", "events", "execute_configs", "decisions"})
        return payload


class TestUnsettledRuns(SessionCase):
    def test_each_exit_between_calls_is_saved_once(self):
        def disconnect():
            self.lose_game()
            for _ in range(2):
                with self.assertRaises(BridgeConnectionError):
                    self.session.observe()

        exits = {
            "left": lambda: (self.leave(), self.session.observe(), self.session.observe()),
            "manual restart": lambda: (self.restart(), self.session.observe(), self.session.observe()),
            "close": lambda: (self.session.close(), self.session.close()),
            "disconnect then close": lambda: (disconnect(), self.session.close()),
        }
        for name, leave in exits.items():
            with self.subTest(name):
                self.setUp()
                self.session.observe()
                self.session.act([BUILD])
                self.assertEqual(self.runs(), [])
                leave()
                payload = self.unsettled()
                self.assertEqual([a["cmd"] for a in payload["actions"]], ["build_tower"])
                self.assertEqual(payload["analysis"]["key"], KEY)

    def test_execute_disconnect_keeps_its_stop(self):
        self.session.observe()
        self.client.set_paused.side_effect = lambda paused: self.lose_game()
        with self.assertRaises(BridgeConnectionError):
            self.session.execute(max_seconds=7)
        payload = self.unsettled()
        self.assertEqual(payload["execute_configs"][0]["max_seconds"], 7)
        self.assertEqual(payload["decisions"],
                         [{"config": 0, "stop_reason": "connection_lost", "snapshot_unavailable": True}])

    def test_lost_receipt_is_in_the_saved_run(self):
        self.client.request.side_effect = BridgeConnectionError("lost")
        with self.assertRaises(BridgeConnectionError):
            self.session.act([BUILD])
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.unsettled()["actions"][0]["settlement"], "unknown")

    def test_interrupted_execute_does_not_leak_into_the_next_one(self):
        self.client.set_paused.side_effect = BridgeProtocolError("bad reply")
        with self.assertRaises(BridgeProtocolError):
            self.session.execute(max_seconds=3)
        self.assertEqual(self.runs(), [])
        self.leave()
        self.session.observe()
        self.assertEqual([d["stop_reason"] for d in self.unsettled()["decisions"]], ["interrupted"])

    def test_empty_run_is_not_saved(self):
        self.push("battle_start", wave=0)
        self.session.observe()
        self.restart()
        self.session.observe()
        self.lose_game()
        with self.assertRaises(BridgeConnectionError):
            self.session.observe()
        self.session.close()
        self.assertEqual((self.runs(), self.notes()), ([], []))

    def test_progress_without_ai_actions_is_saved(self):
        self.push("wave_start")
        self.session.observe()
        self.session.close()
        self.assertEqual(self.unsettled()["events"][0]["type"], "wave_start")

    def test_settled_run_is_never_saved_again(self):
        self.session.act([BUILD])
        self.finish()
        self.session.observe()
        run, note = self.runs() + self.notes()
        before = (run.read_bytes(), note.read_bytes(), run.stat().st_mtime_ns, note.stat().st_mtime_ns)
        self.lose_game()
        with self.assertRaises(BridgeConnectionError):
            self.session.observe()
        self.session.close()
        self.state = _make_initial_state()
        self.state["event_epoch"] = 2
        self.client.get_state.side_effect = lambda **kw: json.loads(json.dumps(self.state))
        self.session.observe()
        self.session.close()
        self.assertEqual(self.runs() + self.notes(), [run, note])
        self.assertEqual(before, (run.read_bytes(), note.read_bytes(), run.stat().st_mtime_ns, note.stat().st_mtime_ns))

    def test_reconnected_battle_settles_into_the_same_file(self):
        self.session.act([BUILD])
        read = self.client.get_state.side_effect
        self.lose_game()
        with self.assertRaises(BridgeConnectionError):
            self.session.observe()
        self.unsettled()
        self.client.get_state.side_effect = read
        self.finish()
        attribution = self.session.observe()[0]["attribution"]
        run, = self.runs()
        self.assertEqual(attribution["attempt_id"], 1)
        self.assertEqual(json.loads(run.read_text(encoding="utf-8"))["analysis"]["outcome"], "victory")

    def test_outcome_known_only_from_events_is_settled(self):
        self.push("game_outcome", outcome={"victory": True, "stars": 2, "lives_left": 12})
        self.session.observe()
        self.leave()
        self.session.observe()
        self.assertEqual(notes.load_note(**KEY, data_dir=self.session._resolve_game_dirs("kr3")[1])["best_stars"], 2)
        self.assertEqual(len(self.runs()), 1)

    def test_client_is_closed_even_if_the_run_cannot_be_saved(self):
        self.session.act([BUILD])
        with patch.object(self.session._recorder, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.session.close()
        self.client.close.assert_called_once()


class TestCorruptNotes(SessionCase):
    BROKEN = {
        "truncated": b'{"key":',
        "not utf-8": b"\xff\xfe{}",
        "not an object": b"[]",
        "wrong field type": json.dumps({"schema_version": 2, "observed_waves": []}).encode(),
        "bad history": json.dumps({"attempt_history": ["W3 leaked"]}).encode(),
        "bad leak": json.dumps({"schema_version": 2, "attempt_history": [{"leaks": [{"wave": 3}]}]}).encode(),
        "other stage": json.dumps({"schema_version": 2, "key": {**KEY, "level_idx": 9}}).encode(),
    }

    def write_note(self, raw):
        path = notes.note_path_for(**KEY, data_dir=self.session._resolve_game_dirs("kr3")[1])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def test_battle_goes_on_and_the_file_is_untouched(self):
        for name, raw in self.BROKEN.items():
            with self.subTest(name):
                self.setUp()
                path = self.write_note(raw)
                digest, _ = self.session.observe()
                self.assertEqual(digest["note_error"]["code"], "NOTE_CORRUPTED")
                self.assertEqual(digest["note_error"]["path"], str(path))
                self.assertNotIn("stage_notes", digest)
                with self.assertRaises(BridgeCommandError) as caught:
                    self.session.inspect(target="notes")
                self.assertEqual(caught.exception.code, "NOTE_CORRUPTED")
                self.client.set_paused.side_effect = lambda paused: self.state.update(paused=True)
                self.assertIn("note_error", self.session.execute()[0])

                self.session.act([BUILD], adjustments=["archer first"])
                self.finish()
                final = self.session.observe()[0]["attribution"]
                self.assertEqual((final["outcome"], final["stars"], final["attempt_id"]), ("victory", 3, None))
                self.assertEqual(final["note_error"]["code"], "NOTE_CORRUPTED")
                self.assertEqual(final["note_error"]["unsaved_adjustments"], ["archer first"])
                run, = self.runs()
                self.assertEqual(final["run_file"], str(run))
                saved = run.read_bytes()
                self.assertNotIn("attribution", self.session.observe()[0])
                self.assertEqual((self.runs(), run.read_bytes()), ([run], saved))
                with self.assertRaisesRegex(BridgeCommandError, "NOTE_CORRUPTED"):
                    self.session.act([{"cmd": "restart_level"}], adjustments=["later"])
                self.assertEqual((self.notes(), path.read_bytes()), ([path], raw))

    def test_unmergeable_facts_are_not_overwritten(self):
        raw = json.dumps({"schema_version": 2, "observed_waves": {"first": {}}}).encode()
        path = self.write_note(raw)
        self.finish()
        analysis = {"key": KEY, "observed_waves": {"1": {"by_path": {}}}}
        with self.assertRaises(notes.NoteCorruptedError):
            notes.update_note_from_analysis(analysis, data_dir=path.parent)
        self.assertEqual((self.notes(), path.read_bytes()), ([path], raw))

    def test_healthy_and_repaired_notes_have_no_error_field(self):
        path = self.write_note(b"{")
        self.assertIn("note_error", self.session.observe()[0])
        path.write_text(json.dumps({"attempts_count": 2, "attempt_history": None}), encoding="utf-8")
        digest, _ = self.session.observe()
        self.assertNotIn("note_error", digest)
        self.assertEqual(digest["stage_notes"]["attempts_count"], 2)
        self.finish()
        final = self.session.observe()[0]["attribution"]
        self.assertEqual(final["attempt_id"], 3)
        self.assertNotIn("note_error", final)

    def test_mcp_observe_is_not_an_error(self):
        self.write_note(b"{")
        mcp, _ = create_server(session=self.session)
        result = asyncio.run(mcp.call_tool("observe", {}))
        self.assertFalse(result.is_error)
        self.assertEqual(json.loads(result.content[0].text)["note_error"]["code"], "NOTE_CORRUPTED")


class TestClientTimeout(unittest.TestCase):
    def test_late_reply_cannot_reach_the_next_request(self):
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        release = threading.Event()

        def serve(conn, slow):
            with conn, conn.makefile("rb") as lines:
                try:
                    for line in lines:
                        if slow:
                            release.wait(2)
                        conn.sendall((json.dumps({"id": json.loads(line)["id"], "ok": True, "data": {}}) + "\n").encode())
                except OSError:
                    return  # the client hung up, as intended

        def accept():
            for slow in (True, False):
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=serve, args=(conn, slow), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        client = KRBridgeClient(port=srv.getsockname()[1], timeout=0.2)
        self.addCleanup(client.close)
        with self.assertRaisesRegex(BridgeConnectionError, "Timed out"):
            client.ping()
        self.assertIsNone(client._sock)
        release.set()
        time.sleep(0.05)
        self.assertEqual([client.ping(), client.ping()], [{}, {}])


class _CurrentBridge(_MockBridgeServer):
    """Phase 3 mock reporting the shipped version, with the remaining smoke commands."""

    drop_epoch = False

    def _handle_req(self, req):
        cmd, params = req["cmd"], req.get("params") or {}
        if cmd in ("move_hero", "cast_ability"):
            return {"id": req["id"], "ok": True, "data": {"action": cmd, **params}}
        self.state.setdefault("event_epoch", 1)
        if cmd == "restart_level":
            epoch = self.state["event_epoch"]
            reply = super()._handle_req(req)
            self.state["event_epoch"] = epoch + 1
            return reply
        reply = super()._handle_req(req)
        if cmd == "ping":
            reply["data"]["bridge_version"] = CURRENT_BRIDGE
        if cmd == "get_events" and not self.drop_epoch:
            reply["data"]["event_epoch"] = self.state["event_epoch"]
        if cmd == "get_state" and self.drop_epoch:
            reply["data"].pop("event_epoch")
        return reply


class TestSmokeScripts(unittest.TestCase):
    def run_phase3(self, bridge, data_dir):
        self.addCleanup(bridge.close)
        return asyncio.run(smoke_phase3.run_smoke_async("127.0.0.1", bridge.port, data_dir, check_slot1_hash=False))

    def test_phase3_passes_on_the_shipped_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = self.run_phase3(_CurrentBridge(), Path(tmp))
            self.assertEqual(summary["status"], "PASS")
            self.assertEqual(summary["ping"]["bridge_version"], CURRENT_BRIDGE)
            self.assertTrue(Path(summary["steps"]["restart_and_persistence"]["note_file"]).is_relative_to(tmp))

    def test_phase3_names_missing_capability_before_any_write(self):
        bridge = _CurrentBridge()
        bridge.drop_epoch = True
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(AssertionError, "event_epoch"):
                self.run_phase3(bridge, Path(tmp))
        self.assertLessEqual({cmd for cmd, _ in bridge.received_cmds}, {"ping", "get_state", "get_events"})

    def test_phase3_default_output_is_temporary(self):
        seen = {}

        async def fake(**kwargs):
            seen.update(kwargs)
            return {"status": "PASS"}

        with patch.object(smoke_phase3, "run_smoke_async", fake), patch("sys.argv", ["smoke_phase3.py"]), \
                patch("builtins.print"):
            self.assertEqual(smoke_phase3.main(), 0)
        path = seen["data_dir"]
        # Clean up only after proving this is our temp directory, never a real sandbox.
        self.assertTrue(path.is_relative_to(tempfile.gettempdir()))
        self.assertFalse(path.is_relative_to(REPO_ROOT))
        self.addCleanup(path.rmdir)
        self.assertEqual(list(path.iterdir()), [])

    def test_phase1b_accepts_current_bridge_and_names_missing_state(self):
        writes = []
        state = _make_initial_state()

        def handler(cmd, params):
            if cmd == "ping":
                return {"ok": True, "data": {"game": "kr3", "bridge_version": CURRENT_BRIDGE, "active_slot_idx": 3}}
            if cmd == "get_state":
                return {"ok": True, "data": state}
            writes.append(cmd)
            return {"ok": False, "error": {"code": "FIRST_WRITE", "message": "reached"}}

        with _CallbackBridgeServer(handler) as srv:
            def run():
                smoke_phase1b.run_smoke("127.0.0.1", srv.port, check_slot1_hash=False)

            with self.assertRaisesRegex(BridgeCommandError, "FIRST_WRITE"):
                run()
            writes.clear()
            del state["abilities"]
            with self.assertRaisesRegex(AssertionError, "abilities"):
                run()
            self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
