"""Corrupt guarded write results after the offline native handlers have run."""

import unittest
from unittest.mock import Mock

from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError, BridgeProtocolError, KRBridgeClient
from tests.support.luajit import GAMES
from tests.support.orders import BUILD, UPGRADE, battle, queue
from tests.support.reinforcements import HERO, POINTS, RETREAT, SAFE, SETUP, during_settlement, spec


def cases(gid="kr1"):
    x, y = POINTS[gid]
    yield "build_tower", "head_unconfirmed", "", []
    yield "move_hero", "move_unconfirmed", SETUP + HERO + "advance=function() h.health.hp=20 end\n", [
        dict(RETREAT, to=dict(x=x, y=y))
    ]
    yield "cast_ability", "cast_unconfirmed", SETUP, [spec(gid)]


class GuardedSettlement(unittest.TestCase):
    def test_corrupt_reply_retires_transport_and_buffer(self):
        for malformed in (b'\xff', b'{"broken"', b'[]', b'{"id":27,"ok":true,"data":{}}'):
            with self.subTest(malformed=malformed):
                client = KRBridgeClient()
                sock = client._sock = Mock()
                sock.recv.return_value = malformed + b'\n{"id":2,"ok":true,"data":{}}\n'
                with self.assertRaises(BridgeProtocolError):
                    client.ping()
                sock.close.assert_called_once()
                self.assertIsNone(client._sock)
                self.assertFalse(client._recv_buf)

    def assert_unknown(self, w, exc, cmd, flag):
        report = exc.detail["standing_orders"]
        self.assertTrue(report[flag])
        self.assertEqual((report["executed"], report["resumes"], report["remaining"]), ([], 0, [BUILD, UPGRADE]))
        self.assertEqual((len(w.sent(cmd)), len(w.guards)), (1, 1))
        action, = w.actions
        self.assertEqual((action["cmd"], action["ok"], action["settlement"]), (cmd, False, "unknown"))
        self.assertTrue(action[flag])
        self.assertNotIn("status", action)
        self.assertIsNot(action.get("settled"), True)
        self.assertIsNone(w.session._running_config)

    def execute_failed(self, w, orders):
        with self.assertRaises(BridgeCommandError) as caught:
            w.session.execute(standing_orders=[queue(BUILD, UPGRADE), *orders], pause_on=SAFE, max_seconds=2)
        return caught.exception

    def test_native_error_after_debit_keeps_unknown_head(self):
        for gid in GAMES:
            with self.subTest(game=gid), battle(during_settlement('error("after debit")'), gid) as w:
                exc = self.execute_failed(w, [])
                self.assertEqual(exc.code, "INTERNAL_ERROR")
                receipt = exc.detail["receipt"]
                self.assertEqual((receipt["gold_before"], receipt["gold_after"]), (300, 230))
                self.assert_unknown(w, exc, "build_tower", "head_unconfirmed")

    def test_encode_error_after_native_write(self):
        for gid in GAMES:
            for cmd, flag, setup, orders in cases(gid):
                failure = f"""
local encode=_REAL_JSON.encode
_REAL_JSON.encode=function(d,...)
    if d.ok and d.data and d.data.action=="{cmd}" then
        error("lost native success")
    end
    return encode(d,...)
end
"""
                with self.subTest(game=gid, cmd=cmd), battle(setup + failure, gid) as w:
                    exc = self.execute_failed(w, orders)
                    self.assertEqual(exc.code, "ENCODE_ERROR")
                    self.assertIn("lost native success", exc.message)
                    self.assert_unknown(w, exc, cmd, flag)

    def test_invalid_utf8_broken_json_and_truncation_never_retry(self):
        for cmd, flag, setup, orders in cases():
            for corrupt in (b'\xff\n', b'{"x":}\n', b'{"ok":true'):
                with self.subTest(cmd=cmd, corrupt=corrupt), battle(setup) as w:
                    recv = w.recv

                    def broken(n):
                        if w.calls[-1][0] == cmd and w.buffer:
                            w.buffer = corrupt
                        return recv(n)

                    w.recv = broken
                    exc = self.execute_failed(w, orders)
                    self.assertEqual(exc.code, "RECEIPT_UNAVAILABLE")
                    self.assertIsNone(w.session._client._sock)
                    self.assert_unknown(w, exc, cmd, flag)

    def test_board_read_failure_cannot_reject_or_prove_the_write(self):
        for cmd, flag, setup, orders in cases():
            with self.subTest(cmd=cmd), battle(setup) as w:
                def break_read(name, params, reply):
                    if name == "get_state" and w.sent(cmd):
                        reply.update(ok=False, error=dict(code="INTERNAL_ERROR", message="read failed",
                                                          detail=dict(write_rejected=True)))

                w.inject = break_read
                exc = self.execute_failed(w, orders)
                self.assert_unknown(w, exc, cmd, flag)
                self.assertIsNotNone(w.actions[0]["receipt"])

    def test_purchase_needs_a_fresh_paused_board(self):
        with battle() as w:
            def unpause(cmd, params, reply):
                if cmd == "get_state" and w.sent("build_tower"):
                    reply["data"]["paused"] = False

            w.inject = unpause
            exc = self.execute_failed(w, [])
            self.assertEqual(exc.code, "UNSETTLED")
            self.assert_unknown(w, exc, "build_tower", "head_unconfirmed")

    def test_blackbox_refuses_success_without_evidence(self):
        for cmd, _, _, _ in cases():
            with self.subTest(cmd=cmd):
                recorder = BlackboxRecorder()
                recorder.record_action(cmd, {}, ok=True, trigger=dict(reason="gold_threshold", tick=301),
                                       result=dict(settled=True))
                action, = recorder.actions
                self.assertFalse(action["ok"])
                self.assertNotIn("status", action)
                self.assertIsNot(action.get("settled"), True)
                self.assertEqual(action["error_code"], "RECEIPT_UNAVAILABLE")
                self.assertEqual(action["settlement"], "unknown")

    def test_blackbox_never_promotes_explicit_uncertainty(self):
        for evidence in (dict(settled=False), dict(settlement="pending"), dict(settlement="unknown"),
                         dict(cast_unconfirmed=True)):
            with self.subTest(evidence=evidence):
                recorder = BlackboxRecorder()
                recorder.record_action("cast_ability", {}, ok=True, receipt=dict(tick=301, tick_ts=10),
                                       trigger=dict(reason="reinforcements_ready", tick=301), result=evidence)
                action, = recorder.actions
                self.assertFalse(action["ok"])
                self.assertNotIn("status", action)

    def test_native_rejection_is_not_an_uncertain_write(self):
        for cmd, flag, setup, orders in cases():
            change = f'before=function(cmd) if cmd=="{cmd}" then store.lives=19 end end'
            with self.subTest(cmd=cmd), battle(setup + change) as w:
                exc = self.execute_failed(w, orders)
                self.assertEqual(exc.code, "STALE_PAUSE")
                self.assertNotIn(flag, exc.detail["standing_orders"])
                action, = w.actions
                self.assertFalse(action["ok"])
                self.assertNotIn(flag, action)
                self.assertNotEqual(action.get("settlement"), "unknown")
                self.assertEqual((action["gold_before"], action["gold_after"]), (300, 300))

    def test_unexpected_exception_cannot_confirm_cast(self):
        with battle(SETUP) as w:
            def fail(cmd, params, reply):
                if cmd == "cast_ability":
                    raise RuntimeError("fault after cast")

            w.inject = fail
            with self.assertRaisesRegex(RuntimeError, "fault after cast"):
                w.session.execute(standing_orders=[spec()], pause_on=SAFE, max_seconds=2)
            action, = w.actions
            self.assertFalse(action["ok"])
            self.assertNotIn("status", action)
            self.assertTrue(action["cast_unconfirmed"])
            self.assertEqual(action["settlement"], "unknown")
            self.assertIsNone(w.session._running_config)
