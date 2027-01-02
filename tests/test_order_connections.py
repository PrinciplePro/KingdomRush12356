"""Two real loopback connections to one offline native battle."""

import json
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

from mcp_bridge.session import TacticalSession
from tactics.bridge_client import BridgeCommandError, CallCancelled, CallCancellation, current_call
from tests.support.luajit import GAMES, native_exchange
from tests.support.orders import BUILD, _ENGINE, queue


# Transfer the bytes and EOF from each accepted socket into its own Lua
# client. A single thread owns this VM, just as the game owns bridge:update.
_RELAY = _ENGINE + """
local sockets = {}
for i=1,2 do
    local s = {}
    function s:receive()
        local line = self.line
        self.line = nil
        if line == "" then return nil, "closed" end
        return nil, "timeout", line
    end
    function s:send(data) self.reply = data; return #data end
    function s:close() self.closed = true end
    sockets[i] = s
    bridge.clients[i] = {sock=s, in_buf="", out_buf=""}
end
function exchange(message)
    local s = sockets[tonumber(message:sub(1,1))]
    assert(not s.closed)
    s.line, s.reply = message:sub(2), nil
    if not store.paused and s.line:find('"poll_epoch"', 1, true) then simulation.do_tick() end
    poll()
    return s.closed and "" or assert(s.reply)
end
"""


class OrderConnections(unittest.TestCase):
    def test_second_session_rejected_then_acquires_after_cancelled_owner_eof(self):
        for game in GAMES:
            with self.subTest(game=game), ExitStack() as stack:
                exchange = stack.enter_context(native_exchange(game, _RELAY))
                listener = stack.enter_context(socket.socket())
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(3)
                peers = {}
                sessions = []
                for index in ("1", "2"):
                    root = stack.enter_context(tempfile.TemporaryDirectory())
                    s = TacticalSession(port=listener.getsockname()[1], data_dir=root, poll_interval=0)
                    sessions.append(s)
                    stack.callback(s.close)
                    s._client.connect()
                    peer = stack.enter_context(listener.accept()[0])
                    peer.settimeout(3)
                    peers[index] = peer, stack.enter_context(peer.makefile("rb"))

                def relay(index, expected, *, withhold=False):
                    peer, reader = peers[index]
                    line = reader.readline().decode()
                    self.assertEqual(json.loads(line)["cmd"] if line else None, expected)
                    reply = exchange(index + line)
                    if not withhold and reply:
                        peer.sendall(reply.encode())
                    return json.loads(reply) if reply else None

                owner, other = sessions
                cancel = CallCancellation()

                def execute():
                    with current_call.set(cancel):
                        return owner.execute(max_seconds=2, standing_orders=[queue(BUILD, reserve_gold=300)])

                pool = stack.enter_context(ThreadPoolExecutor(2))
                stack.callback(cancel.cancel)
                first = pool.submit(execute)
                for cmd in ("get_state", "get_events", "get_events", "configure_auto_pause"):
                    self.assertTrue(relay("1", cmd)["ok"])
                # Keep A blocked reading while its native battle is running.
                self.assertFalse(relay("1", "set_paused", withhold=True)["data"]["paused"])
                second = pool.submit(other.execute, max_seconds=1)
                # B can read the battle_start event, but cannot ACK it.
                for cmd in ("get_state", "get_events", "get_events"):
                    relay("2", cmd)
                with self.assertRaises(BridgeCommandError) as busy:
                    second.result(3)
                self.assertEqual(busy.exception.code, "ORDER_BUSY")
                self.assertEqual(other._last_event_seq, 0)
                foreign_write = pool.submit(other._client.set_paused, True)
                relay("2", "set_paused")
                with self.assertRaises(BridgeCommandError) as rejected:
                    foreign_write.result(3)
                self.assertEqual(rejected.exception.code, "ORDER_BUSY")
                cancel.cancel()
                relay("1", None)
                with self.assertRaises(CallCancelled):
                    first.result(3)
                self.assertEqual(owner._recorder.actions[-1]["settlement"], "unknown")

                observed = pool.submit(other._client.get_state)
                relay("2", "get_state")
                state = observed.result(3)
                self.assertTrue(state["paused"])
                self.assertFalse(state.get("last_auto_pause"))
                self.assertEqual(state["auto_pause_config"]["gold_threshold"], 0)
                self.assertEqual(state["battle"]["gold"], 300)
                next_call = pool.submit(other.execute, max_seconds=1, standing_orders=[queue(BUILD)])
                for cmd in ("get_state", "get_events", "get_events", "configure_auto_pause", "set_paused",
                            "get_state", "build_tower", "get_state", "set_paused"):
                    self.assertTrue(relay("2", cmd)["ok"])
                for _ in range(40):
                    if relay("2", "get_state")["data"]["paused"]:
                        break
                if relay("2", "get_events")["data"]["events"]:
                    relay("2", "get_events")
                result = next_call.result(3)[0]
                self.assertEqual(result["stop_reason"], "max_run_seconds")
                self.assertEqual(result["battle"]["gold"], 230)
