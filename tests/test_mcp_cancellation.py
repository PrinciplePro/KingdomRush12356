"""Real MCP stdio cancellation against a loopback-only offline LuaJIT battle."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support.orders import BUILD, battle, queue


class StdioCancellation(unittest.TestCase):
    def test_cancel_execute_before_initial_release(self):
        asyncio.run(self.exercise("execute", "configure_auto_pause"))

    def test_cancel_legacy_execute_in_poll(self):
        asyncio.run(self.exercise("execute", "poll"))

    def test_cancel_execute_during_cold_card_read(self):
        asyncio.run(self.exercise("execute", "cold"))

    def test_cancel_execute_with_inflight_purchase(self):
        asyncio.run(self.exercise("execute", "build_tower"))

    def test_cancel_act_with_inflight_purchase(self):
        asyncio.run(self.exercise("act", "build_tower"))

    def test_cancel_reads_and_reject_concurrent_tools(self):
        for tool in ("observe", "inspect"):
            with self.subTest(tool=tool):
                asyncio.run(self.exercise(tool, "get_state"))

    async def serve(self, reader, writer, wire, hold):
        # Run the original command, including any debit, then withhold
        # exactly one reply. Cancellation must wake a real blocking recv.
        held = False
        try:
            while line := await reader.readline():
                request = json.loads(line)
                cmd = request["cmd"]
                self.calls.append(cmd)
                reply = wire.exchange(line.decode())
                match = cmd == hold
                if cmd == "get_state":
                    match |= hold == "poll" and "poll_epoch" in request["params"]
                    match |= hold == "cold" and request["params"].get("cards_only") is True
                if match and not self.withheld.done():
                    held = True
                    self.withheld.set_result(json.loads(reply))
                    continue
                writer.write(reply.encode())
                await writer.drain()
        except ConnectionResetError:
            if not held:  # A Windows shutdown can deliver a reset instead of EOF.
                raise
        finally:
            writer.close()
            if held:
                self.disconnected.set()

    async def send(self, method, params, number=None):
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if number is not None:
            msg["id"] = number
        self.process.stdin.write(json.dumps(msg).encode() + b"\n")
        await self.process.stdin.drain()

    async def read(self, number, timeout=3):
        msg = json.loads(await asyncio.wait_for(self.process.stdout.readline(), timeout))
        self.assertEqual(msg["id"], number, msg)
        return msg["result"]

    async def exercise(self, tool, hold):
        setup = 'put("tower_arcane_wizard","04")' if hold == "cold" else ""
        with tempfile.TemporaryDirectory() as tmp, battle(setup) as wire:
            self.calls = []
            self.withheld = asyncio.get_running_loop().create_future()
            self.disconnected = asyncio.Event()
            peers = []

            def accept(reader, writer):
                peers.append(asyncio.create_task(self.serve(reader, writer, wire, hold)))

            async with await asyncio.start_server(accept, "127.0.0.1", 0) as listener:
                port = listener.sockets[0].getsockname()[1]
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable, "-B", "-m", "mcp_bridge.server", "--host", "127.0.0.1",
                    "--port", str(port), "--data-dir", tmp, cwd=Path(__file__).resolve().parents[1],
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )

                try:
                    await self.cancel_request(tool, hold)
                    self.assertEqual(len(peers), 2)
                finally:
                    self.process.stdin.close()
                    try:
                        await asyncio.wait_for(self.process.wait(), 4)
                    except TimeoutError:
                        self.process.kill()
                        await self.process.wait()
                    await asyncio.wait_for(asyncio.gather(*peers), 3)
                self.assertEqual(self.process.returncode, 0, await self.process.stderr.read())
            if hold in ("configure_auto_pause", "build_tower"):
                path, = Path(tmp).glob("*/runs/*.json")
                action, = json.loads(path.read_text(encoding="utf-8"))["actions"]
                self.assertEqual((action["cmd"], action["ok"], action["settlement"]),
                                 (hold, False, "unknown"))
                self.assertEqual(action["error_code"], "RECEIPT_UNAVAILABLE")
                if hold == "build_tower" and tool == "execute":
                    self.assertTrue(action["head_unconfirmed"])

    async def cancel_request(self, tool, hold):
        await self.send("initialize", dict(protocolVersion="2025-03-26", capabilities={},
                                           clientInfo=dict(name="offline", version="1")), 1)
        await self.read(1, 15)
        await self.send("notifications/initialized", {})
        orders = [BUILD, dict(BUILD, holder_id="02")]
        if hold == "cold":
            orders = [dict(cmd="buy_tower_power", holder_id="04", power="teleport")]
        args = {"observe": {}, "inspect": {}, "act": dict(orders=orders),
                "execute": {} if hold == "poll" else dict(standing_orders=[queue(*orders)])}
        await self.send("tools/call", dict(name=tool, arguments=args[tool]), 2)
        try:
            receipt = await asyncio.wait_for(self.withheld, 3)
        except TimeoutError:
            self.fail(f"No {hold} after {self.calls}: {await self.read(2)}")
        self.assertTrue(receipt["ok"], receipt)
        if hold == "build_tower":
            self.assertEqual(receipt["data"]["receipt"]["gold_after"], 230)
        before_cancel = list(self.calls)
        if hold == "get_state":
            for num, (name, params) in enumerate(args.items(), 10):
                await self.send("tools/call", dict(name=name, arguments=params), num)
                result = await self.read(num)
                self.assertTrue(result["isError"])
                error = json.loads(result["content"][0]["text"])["error"]
                self.assertEqual(error["code"], "SESSION_BUSY")
            self.assertFalse(self.disconnected.is_set())
            self.assertEqual(self.calls, ["get_state"])
        await self.send("notifications/cancelled", dict(requestId=2))
        await asyncio.wait_for(self.disconnected.wait(), 2)
        self.assertEqual(self.calls, before_cancel)
        advanced = tool == "execute" and hold != "configure_auto_pause"
        self.assertEqual(self.calls.count("set_paused"), int(advanced))
        self.assertEqual(self.calls.count("build_tower"), int(hold == "build_tower"))
        self.assertNotIn("buy_tower_power", self.calls)

        # The SDK suppresses the cancelled response. A fresh call can only
        # use a new connection once the old worker exits.
        async with asyncio.timeout(3):
            number = 20
            while True:
                await self.send("tools/call", dict(name="observe", arguments={}), number)
                result = await self.read(number)
                payload = json.loads(result["content"][0]["text"])
                if not result["isError"]:
                    break
                self.assertEqual(payload["error"]["code"], "SESSION_BUSY")
                number += 1
        self.assertEqual(payload["battle"]["gold"], 230 if hold == "build_tower" else 300)
        self.assertTrue(set(self.calls[len(before_cancel):]) <= {"get_state", "get_events"})
