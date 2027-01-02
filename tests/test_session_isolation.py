"""Synchronization at the synchronous Session API and the MCP worker boundary."""

import asyncio
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import anyio

from mcp_bridge import session as session_module
from mcp_bridge.server import create_server
from tactics.bridge_client import BridgeCommandError, CallCancellation, CallCancelled, current_call
from tactics.executor import Executor
from tests.support.orders import BLOCK, BUILD, UNBLOCK, battle, queue
from tests.support.reinforcements import HERO, RETREAT, SAFE, SETUP, spec


class SessionIsolation(unittest.TestCase):
    def test_worker_checks_cancelled_scope_before_the_async_task_resumes(self):
        b = self.enterContext(battle(BLOCK))
        server, session = create_server(session=b.session)
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        decide, execute = Executor.next_step, session.execute

        def delayed(*args):
            decision = decide(*args)
            entered.set()
            self.assertTrue(release.wait(3))
            return decision

        def tracked(**kw):
            try:
                return execute(**kw)
            finally:
                finished.set()

        async def run():
            async with anyio.create_task_group() as group:
                group.start_soon(server.call_tool, "execute", {"standing_orders": [UNBLOCK]})
                self.assertTrue(await anyio.to_thread.run_sync(entered.wait, 2))
                group.cancel_scope.cancel()
                release.set()
                # Deliberately delay the async exception handler. The worker
                # already has a cancelled parent scope at the send boundary.
                self.assertTrue(finished.wait(2))

        with patch.object(Executor, "next_step", delayed), patch.object(session, "execute", tracked):
            anyio.run(run)
        self.assertFalse(b.actions or b.sent("click_entity"))
        self.assertEqual(len(b.guards), 1)

    def test_cancel_restart_after_outcome_updates_existing_blackbox_only(self):
        b = self.enterContext(battle("store.game_outcome={victory=true, stars=3}"))
        session = b.session
        session.observe()
        run = Path(session._last_attribution["run_file"])
        note = Path(session._last_attribution["note_file"])
        original = note.read_bytes()
        cancel = CallCancellation()

        def interrupt(cmd, params, response):
            if cmd == "restart_level":
                cancel.cancel()

        b.inject = interrupt
        with current_call.set(cancel), self.assertRaises(CallCancelled):
            session.act([{"cmd": "restart_level"}])
        action, = json.loads(run.read_text(encoding="utf8"))["actions"]
        self.assertEqual((action["cmd"], action["ok"], action["settlement"]), ("restart_level", False, "unknown"))
        self.assertEqual(note.read_bytes(), original)

    def test_anyio_cancellation_interrupts_sleep_and_never_polls(self):
        with battle() as w:
            server, session = create_server(session=w.session)
            session.poll_interval = 4
            sleeping, finished = threading.Event(), threading.Event()
            wait, execute = session_module._wait, session.execute

            def sleeping_poll(seconds):
                sleeping.set()
                wait(seconds)

            def call(**kwargs):
                try:
                    return execute(**kwargs)
                finally:
                    finished.set()

            async def run():
                async with anyio.create_task_group() as group:
                    group.start_soon(server.call_tool, "execute", {"standing_orders": [queue(BUILD)]})
                    self.assertTrue(await anyio.to_thread.run_sync(sleeping.wait, 2))
                    group.cancel_scope.cancel()
                self.assertTrue(await anyio.to_thread.run_sync(finished.wait, 2))

            with patch.object(session_module, "_wait", sleeping_poll), patch.object(session, "execute", call):
                anyio.run(run)
            self.assertEqual(w.calls[-1][0], "set_paused")
            self.assertEqual(len(w.guards), 1)
            self.assertFalse(w.actions)
            self.assertIsNone(session._running_config)
            self.assertIsNone(session._client._sock)

    def test_cancel_during_encoding_is_not_an_inflight_write(self):
        encode = json.dumps

        def interrupt(payload, *args, **kwargs):
            if isinstance(payload, dict) and payload.get("cmd") == "build_tower" and "id" in payload:
                cancel.cancel()
            return encode(payload, *args, **kwargs)

        for manual in (False, True):
            cancel = CallCancellation()
            with self.subTest(manual=manual), battle() as w, current_call.set(cancel), \
                    patch("tactics.bridge_client.json.dumps", interrupt):
                with self.assertRaises(CallCancelled) as exc:
                    if manual:
                        w.session.act([BUILD])
                    else:
                        w.run(BUILD)
                self.assertFalse(exc.exception.issued)
                self.assertFalse(w.sent("build_tower") or w.actions)
                if not manual:
                    self.assertNotIn("head_unconfirmed", exc.exception.detail["standing_orders"])

    def test_cancel_inflight_configuration_and_initial_unpause(self):
        for orders in (None, [UNBLOCK]):
            for target in ("configure_auto_pause", "set_paused"):
                with self.subTest(orders=orders, target=target), battle() as w:
                    cancel = CallCancellation()
                    w.inject = lambda cmd, params, resp: cancel.cancel() if cmd == target else None
                    with current_call.set(cancel), self.assertRaises(CallCancelled):
                        w.session.execute(standing_orders=orders)
                    self.assertEqual(w.calls[-1][0], target)
                    row, = w.actions
                    self.assertEqual((row["cmd"], row["ok"], row["settlement"]), (target, False, "unknown"))
                    self.assertIsNone(w.session._client._sock)
                    self.assertIsNone(w.session._running_config)

    def test_cancel_inflight_or_during_confirmation_does_not_confirm_or_replay(self):
        for cmd, flag, setup, orders in (
            ("build_tower", "head_unconfirmed", "", []),
            ("move_hero", "move_unconfirmed", SETUP + HERO + "advance=function() h.health.hp=20 end", [RETREAT]),
            ("cast_ability", "cast_unconfirmed", SETUP, [spec()]),
        ):
            for read in (False, True):
                with self.subTest(cmd=cmd, confirmation=read), battle(setup) as w:
                    cancel = CallCancellation()

                    def interrupt(name, params, response):
                        if w.sent(cmd) and name == ("get_state" if read else cmd):
                            cancel.cancel()

                    w.inject = interrupt
                    with current_call.set(cancel), self.assertRaises(CallCancelled) as exc:
                        w.session.execute(standing_orders=[*orders, queue(BUILD)], pause_on=SAFE)
                    row, = w.actions
                    self.assertTrue(exc.exception.detail["standing_orders"][flag] and row[flag])
                    self.assertEqual((row["cmd"], row["ok"], row["settlement"]), (cmd, False, "unknown"))
                    self.assertNotIn("status", row)
                    self.assertEqual((len(w.sent(cmd)), len(w.guards)), (1, 1))
                    self.assertIsNone(w.session._client._sock)

    def test_cancel_unblock_or_resume_inflight(self):
        for target in ("click_entity", "set_paused"):
            with self.subTest(target=target), battle(BLOCK) as w:
                cancel = CallCancellation()

                def interrupt(cmd, params, response):
                    if cmd == target and not params["pause_guard"].get("initial"):
                        cancel.cancel()

                w.inject = interrupt
                with current_call.set(cancel), self.assertRaises(CallCancelled):
                    w.session.execute(standing_orders=[UNBLOCK])
                row = w.actions[-1]
                self.assertEqual((row["cmd"], row["ok"], row["settlement"]), (target, False, "unknown"))
                self.assertEqual(w.calls[-1][0], target)
                self.assertEqual(len(w.sent("click_entity")), 1)

    def test_cancel_manual_batch_while_reading_a_missing_receipt(self):
        with battle() as w:
            cancel = CallCancellation()

            def interrupt(cmd, params, response):
                if cmd == "build_tower":
                    response["data"].pop("receipt")
                elif cmd == "get_state" and w.sent("build_tower"):
                    cancel.cancel()

            w.inject = interrupt
            with current_call.set(cancel), self.assertRaises(CallCancelled):
                w.session.act([BUILD, dict(BUILD, holder_id="02")])
            row, = w.actions
            self.assertEqual((row["cmd"], row["ok"], row["settlement"]), ("build_tower", False, "unknown"))
            self.assertEqual(len(w.sent("build_tower")), 1)

    def test_each_operation_excludes_all_four_before_io(self):
        for index in range(4):
            b = self.enterContext(battle())
            session = b.session
            request = session._client.request
            entered, release = threading.Event(), threading.Event()

            def gated(*args, **kw):
                if not entered.is_set():
                    entered.set()
                    self.assertTrue(release.wait(3))
                return request(*args, **kw)

            session._client.request = gated
            calls = [session.observe, lambda: session.inspect(target="enemies"),
                     lambda: session.act([dict(cmd="set_paused", paused=True)]), session.execute]
            with self.subTest(owner=index), ThreadPoolExecutor(1) as pool:
                owner = pool.submit(calls[index])
                try:
                    self.assertTrue(entered.wait(3))
                    for call in calls:
                        with self.assertRaises(BridgeCommandError) as busy:
                            call()
                        self.assertEqual(busy.exception.code, "SESSION_BUSY")
                    self.assertEqual(b.calls, [])
                    self.assertIsNone(session._recorder)
                    self.assertIsNone(session._running_config)
                    self.assertEqual(session._last_event_seq, 0)
                finally:
                    release.set()
                owner.result(timeout=3)
                session.observe()

    def test_cancelling_a_delayed_decision_prevents_dispatch(self):
        for late in ("click_entity", "set_paused", "build_tower"):
            with self.subTest(late=late):
                asyncio.run(self._cancel_decision(late))

    async def _cancel_decision(self, late):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = Executor.next_step

        def decide(*args):
            step = original(*args)
            if step and step[0] == late:
                entered.set()
                self.assertTrue(release.wait(3))
            return step

        purchase = late == "build_tower"
        with battle("" if purchase else BLOCK) as w, patch.object(Executor, "next_step", decide):
            session, calls = w.session, w.calls
            orders = [queue(BUILD)] if purchase else [UNBLOCK]
            execute = session.execute

            def tracked(**kw):
                try:
                    return execute(**kw)
                finally:
                    finished.set()

            session.execute = tracked
            server, _ = create_server(session=session)
            task = asyncio.create_task(server.call_tool("execute", {"standing_orders": orders}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                prior = list(calls)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(await asyncio.to_thread(finished.wait, 3))
            self.assertEqual(calls, prior)
            self.assertIsNone(session._running_config)
            self.assertIsNone(session._client._sock)
            self.assertEqual([a["cmd"] for a in session._recorder.actions],
                             ["click_entity"] if late == "set_paused" else [])
