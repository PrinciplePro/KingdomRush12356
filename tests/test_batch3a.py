"""Batch 3A offline tests. Gameplay entities and callbacks come from the Steam archives."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from mcp_bridge.session import ALLOWED_ACT_COMMANDS, TacticalSession
from tactics.bridge_client import BridgeCommandError, BridgeConnectionError, BridgeProtocolError, KRBridgeClient
from tests.test_batch2 import _CallbackBridgeServer, _run_native
from tests.test_phase3 import _make_initial_state, _MockBridgeServer


_BATTLE = """
local store = {
    level_idx = 1, level_mode = GAME_MODE_CAMPAIGN, level_difficulty = 3, level = {},
    wave_group_number = 0, wave_group_total = 15, lives = 20, player_gold = 300,
    tick = 300, tick_ts = 10, ts = 10, tick_length = 1/30, paused = true, entities = {},
}
local gui = { pauseview = { hidden = true }, notiview = { hidden = true }, list_heroes = function() return {} end }
local function tick()
    store.tick = store.tick + 1
    store.tick_ts = store.tick_ts + store.tick_length
end
simulation.do_tick = tick
game = { store = store, game_gui = gui, simulation = simulation }
director = { active_item = game }
local bridge = require("kr_ai_bridge")
bridge:init()
local function send(cmd, params)
    return bridge.dispatch_request({ cmd = cmd, params = params })
end
local function call(cmd, params)
    local r = send(cmd, params)
    assert(r.ok, r.error and r.error.message)
    return r.data
end
local function spawn(name)
    local e = E:create_entity(name)
    store.entities[e.id] = e
    return e
end
"""


class TestNativeBatch3A(unittest.TestCase):
    def run_native(self, gid: str, body: str) -> None:
        self.assertTrue(_run_native(gid, _BATTLE + body + '\nreturn _REAL_JSON.encode({ok=true})')["ok"])

    def test_all_writes_slot3_only_reads_and_manual_play_untouched(self) -> None:
        commands = sorted(ALLOWED_ACT_COMMANDS | {"configure_auto_pause"})
        for gid in ("kr1", "kr2", "kr3"):
            with self.subTest(gid=gid):
                self.run_native(gid, """
local storage = require("storage")
call("get_state")
call("configure_auto_pause", { enabled=true, wave_start=true })
local function blocked(slot, code)
    storage.active_slot_idx = slot
    for _,cmd in ipairs({""" + ", ".join(map(json.dumps, commands)) + """}) do
        local r = send(cmd, { paused=false, enabled=false })
        assert(not r.ok and r.error.code == code, cmd .. " " .. _REAL_JSON.encode(r))
    end
    assert(store.paused and bridge.auto_pause.enabled)
    assert(call("ping").active_slot_idx == slot)
    assert(call("get_state").active_slot_idx == slot)
    assert(call("get_events").last_seq >= 1)
    store.paused = false
    store.wave_group_number = store.wave_group_number + 1
    bridge:update(1/30)
    assert(not store.paused and not bridge.last_error)
    assert(send("set_paused", {paused=true}).error.code == code)
    store.paused = true
end
blocked(nil, "NO_ACTIVE_SLOT")
blocked(1, "SLOT_1_PROTECTED")
blocked(2, "SLOT_3_REQUIRED")
blocked("3", "SLOT_3_REQUIRED")
storage.active_slot_idx = 3
call("configure_auto_pause", {enabled=true, gold_threshold=200, life_lost=true, clear_last=true})
call("set_paused", {paused=false})
store.wave_group_number = store.wave_group_number + 1
store.lives = store.lives - 1
bridge:update(1/30)
local st = call("get_state")
assert(st.paused and st.last_auto_pause.reason == "life_lost")
assert(table.concat(st.other_pause_reasons, ",") == "wave_start,gold_threshold")
-- The lower priority gold trigger must still be armed on the next advance.
call("set_paused", {paused=false})
bridge:update(1/30)
assert(call("get_state").last_auto_pause.reason == "gold_threshold")
""")

    def test_kr2_indiana_all_native_buttons_obey_click_window(self) -> None:
        self.run_native("kr2", """
store.level_idx = 11
local buttons = {}
for _,suffix in ipairs({"a","b","c"}) do
    local e = spawn("indiana_puzzle_button_" .. suffix)
    assert(e.ui.can_click == false)
    assert(send("click_entity", {entity_id=e.id}).error.code == "NOT_CLICKABLE")
    table.insert(buttons,e)
end
assert(not call("get_state").interactables)
-- level11.lua toggles the existing UI field on activation/completion.
store.wave_group_number = 6
for _,e in ipairs(buttons) do e.ui.can_click = true end
local items = call("get_state").interactables
assert(#items == 3)
for i,e in ipairs(buttons) do
    assert(items[i].id == e.id and items[i].ready)
    call("click_entity", {entity_id=e.id})
    assert(e.ui.clicked)
    e.ui.clicked, e.ui.can_click = false, false
end
assert(not call("get_state").interactables)
""")

    def test_real_level_callbacks_only_on_cast_including_malik(self) -> None:
        for gid in ("kr1", "kr3"):
            with self.subTest(gid=gid):
                self.run_native(gid, """
local fired, near_path = 0, false
gui.power_1 = { mode="ready", fire=function() fired = fired+1 end }
P.valid_node_nearby = function() return near_path end
package.loaded.grid_db = {cell_is=function() return false end}
local function level(idx)
    store.level_idx = idx
    store.level = require(string.format("data.levels.level%02d",idx))
    assert(type(store.level.fn_can_power) == "function")
end
local function target(rect)
    return {slot=1, x=rect.pos.x + rect.size.x/2, y=rect.pos.y + rect.size.y/2}
end
if KR_GAME == "kr1" then
    level(8)
    local holder = spawn("tower_sasquash_holder")
    call("cast_ability", target(holder.unfreeze_rect))
    level(10)
    call("cast_ability", {slot=1, x=150,y=500})
    level(12)
    call("cast_ability", {slot=1, x=120,y=340})
    assert(fired == 3)
else
    level(17)
    local malik = spawn("malik_slave_controller")
    local native, calls = store.level.fn_can_power, 0
    store.level.fn_can_power = function(level, s, mode, point)
        calls = calls + 1
        assert(s == store and mode == GUI_MODE_POWER_1)
        return native(level, s, mode, point)
    end
    local pt = target(malik.thunder_rect)
    assert(send("cast_ability", pt).error.code == "INVALID_TERRAIN")
    malik.ready_to_free = true
    for i=1,3 do call("get_state"); call("get_events"); bridge:update(1/30) end
    assert(not malik.got_thunder and fired == 0 and calls == 1)
    gui.power_1.mode = "cooldown"
    assert(send("cast_ability", pt).error.code == "ABILITY_COOLDOWN")
    gui.power_1.mode = "ready"
    near_path = true
    call("cast_ability", pt)
    assert(not malik.got_thunder and fired == 1 and calls == 1)
    near_path = false
    call("cast_ability", pt)
    assert(malik.got_thunder and fired == 2 and calls == 2)
end
""")

    def test_kr1_elf_native_door_pending_charge_and_no_sale(self) -> None:
        self.run_native("kr1", """
store.level_idx = 5
local elf = spawn("tower_elf")
elf.tower.holder_id = "5"
elf.barrack.rally_pos = {x=300,y=450}
assert(elf.barrack.has_door and elf.tower.can_be_sold)
local tower = call("get_state").towers[1]
assert(not tower.can_be_sold and tower.refund_gold == nil)
local order = {tower_id=elf.id}
assert(send("sell_tower", order).error.code == "CANNOT_SELL_TOWER")
local co = coroutine.create(elf.main_script.update)
assert(coroutine.resume(co,elf,store))
simulation.do_tick = function()
    tick()
    assert(coroutine.resume(co))
end
local r = call("buy_tower_soldier", order)
assert(not r.settled and r.settlement == "pending" and r.expected_cost == 100 and r.cost == 0)
assert(r.receipt.tick == 302 and r.receipt.tick_ts == store.tick_ts)
assert(r.receipt.gold_after == 300 and r.receipt.gold_before == 300)
assert(elf.barrack.unit_bought == "soldier_elf" and #elf.barrack.soldiers == 0)
local dup = send("buy_tower_soldier", order)
assert(dup.error.code == "TOWER_BUSY" and dup.error.detail.receipt.tick == 302)
-- Simulate the renderer completing the open animation. Native scripts.lua does the rest.
for _,sp in pairs(elf.render.sprites) do sp.runs=1 end
simulation.do_tick()
assert(store.player_gold == 200 and #elf.barrack.soldiers == 1 and not elf.barrack.unit_bought)
""")

    def test_ring_capacity_ack_replay_overflow_and_epoch_reset(self) -> None:
        self.run_native("kr3", """
local epoch = call("get_state").event_epoch
local function waves(n)
    for i=1,n do
        store.wave_group_number = store.wave_group_number + 1
        bridge:update(1/30)
    end
    assert(not bridge.last_error, bridge.last_error)
end
waves(4095)
local page = call("get_events", {since_seq=0, limit=200})
assert(page.last_seq == 4096 and page.first_seq == 1 and page.dropped_events == 0)
assert(#page.events == 200 and page.events[200].seq == 200)
waves(17)
page = call("get_events", {since_seq=0, limit=200})
assert(page.first_seq == 18 and page.events[1].seq == 18 and page.dropped_events == 17)
assert(call("get_state").dropped_events == 17)
local cursor = 17
while cursor < 4113 do
    local p = call("get_events", {since_seq=cursor,limit=200,event_epoch=epoch})
    assert(#p.events > 0)
    for _,ev in ipairs(p.events) do cursor=cursor+1; assert(ev.seq == cursor) end
end
assert(bridge.event_log.acked_seq == 0)
local ack = {since_seq=cursor,ack_seq=cursor,event_epoch=epoch,limit=0}
assert(#call("get_events", ack).events == 0)
local replay = call("get_events", {since_seq=0,limit=500})
assert(#replay.events == 256 and replay.first_seq == 4113-255)
waves(4096)
assert(call("get_events").dropped_events == 17)
waves(1)
assert(call("get_events").dropped_events == 18)
store.level_idx = 2
local st = call("get_state")
assert(st.event_seq == 1 and st.event_epoch ~= epoch and not st.dropped_events)
assert(send("get_events", ack).error.code == "BATTLE_CHANGED")
assert(call("get_events").dropped_events == 0 and bridge.event_log.acked_seq == 0)
""")


class TestSessionBatch3A(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = TacticalSession(data_dir=tmp.name, poll_interval=0)
        self.client = Mock()
        self.session._client = self.client
        self.state = _make_initial_state()
        self.client.get_state.return_value = self.state
        self.client.get_events.return_value = {"events": [], "last_seq": 0}

    def test_slot_preflight_and_read_only_tools(self) -> None:
        for slot, code in (
            (None, "NO_ACTIVE_SLOT"), (1, "SLOT_1_PROTECTED"), (2, "SLOT_3_REQUIRED"),
            ("3", "SLOT_3_REQUIRED"), (4, "SLOT_3_REQUIRED"),
        ):
            self.state["active_slot_idx"] = slot
            self.session.observe()
            self.session.inspect(target="topology")
            with self.assertRaisesRegex(BridgeCommandError, code):
                self.session.execute()
            for cmd in ALLOWED_ACT_COMMANDS:
                with self.assertRaisesRegex(BridgeCommandError, code):
                    self.session.act([{"cmd": cmd}])
        self.client.request.assert_not_called()
        self.client.set_paused.assert_not_called()
        self.client.configure_auto_pause.assert_not_called()

    def test_paging_ack_replay_restart_and_overflow(self) -> None:
        requests = []
        self.state.update(event_epoch=11, event_seq=701)

        def handler(cmd, params):
            if cmd == "get_state":
                return {"ok": True, "data": self.state}
            requests.append(params)
            last = self.state["event_seq"]
            start = 1 + self.state.get("dropped_events", 0)
            first = max(start, params["since_seq"] + 1)
            rows = [{"seq": i, "type": "wave_start"} for i in range(first, min(last + 1, first + params["limit"]))]
            return {"ok": True, "data": dict(
                events=rows, first_seq=start, last_seq=last, event_epoch=self.state["event_epoch"],
                dropped_events=start - 1,
            )}

        server = self.enterContext(_CallbackBridgeServer(handler))
        self.session._client = KRBridgeClient(port=server.port)
        self.addCleanup(self.session.close)
        replay, _ = self.session.observe(since_event_seq=500)
        self.assertEqual(len(replay["new_events"]), 201)
        self.assertFalse(any("ack_seq" in p for p in requests))
        self.assertEqual(replay["event_seq"], 0)
        requests.clear()
        full, _ = self.session.observe()
        self.assertEqual([ev["seq"] for ev in full["new_events"]], list(range(1, 702)))
        self.assertEqual([ev["seq"] for ev in self.session._recorder.events], list(range(1, 702)))
        self.assertEqual([p["since_seq"] for p in requests], [0, 200, 400, 600, 701])
        self.assertEqual(requests[-1], dict(event_epoch=11, since_seq=701, limit=0, ack_seq=701))
        self.assertEqual(self.session.observe()[0]["new_events"], [])
        self.assertEqual(self.session.inspect(target="blackbox")["event_count"], 701)
        # Same map, same seq watermark as before. Only the epoch distinguishes the restart.
        self.state.update(event_epoch=12, dropped_events=9)
        new, _ = self.session.observe()
        self.assertEqual((new["dropped_events"], new["first_available_seq"]), (9, 10))
        self.assertEqual(new["new_events"][0]["seq"], 10)
        self.assertEqual(requests[-1], dict(event_epoch=12, since_seq=701, limit=0, ack_seq=701))
        self.assertEqual(self.session.inspect(target="blackbox")["analysis"]["dropped_events"], 9)
        self.state.update(event_epoch=13, event_seq=1, dropped_events=0)
        self.state["battle"]["level_idx"] = 2
        next_level, _ = self.session.observe()
        self.assertNotIn("dropped_events", next_level)
        self.assertEqual(next_level["event_seq"], 1)
        self.assertEqual(self.session.inspect(target="blackbox")["event_count"], 1)

    def test_short_page_then_broken_page_cannot_skip_or_ack(self) -> None:
        self.state.update(event_seq=3, event_epoch=7)
        self.client.get_events.side_effect = [
            dict(event_epoch=7, events=[{"seq": 1}], last_seq=3),
            dict(event_epoch=7, events=[], last_seq=3),
        ]
        with self.assertRaises(BridgeProtocolError):
            self.session.observe()
        self.assertEqual(self.session._last_event_seq, 0)
        self.assertEqual(self.client.get_events.call_args.kwargs["since_seq"], 1)
        self.assertNotIn("ack_seq", self.client.get_events.call_args.kwargs)
        self.client.get_events.side_effect = [
            dict(event_epoch=7, events=[{"seq": 1}], last_seq=3),
            dict(event_epoch=8, events=[{"seq": 2}], last_seq=3),
        ]
        with self.assertRaisesRegex(BridgeCommandError, "BATTLE_CHANGED"):
            self.session.observe()
        self.assertEqual(self.session._last_event_seq, 0)
        self.assertEqual(self.session._recorder.events, [])

    def test_lost_reply_does_not_repeat_purchase(self) -> None:
        self.client.request.side_effect = BridgeConnectionError("lost receipt")
        with self.assertRaises(BridgeConnectionError):
            self.session.act([{"cmd": "buy_tower_soldier", "holder_id": "5"}])
        self.assertEqual(self.client.request.call_count, 1)
        self.assertEqual(self.session._recorder.actions[-1]["settlement"], "unknown")

    def test_manual_switch_during_execute_keeps_old_trace_without_a_false_outcome(self) -> None:
        def switch_map(paused):
            self.state["battle"].update(level_idx=2, gold=999)

        self.client.set_paused.side_effect = switch_map
        self.client.configure_auto_pause.return_value = {}
        digest, _ = self.session.execute(max_seconds=7)
        self.assertEqual(digest["stop_reason"], "battle_changed")
        old, = self.session.runs_dir.glob("*.json")
        payload = json.loads(old.read_text(encoding="utf-8"))
        self.assertEqual(payload["analysis"]["key"]["level_idx"], 1)
        self.assertEqual(payload["analysis"]["outcome"], "in_progress")
        self.assertEqual(payload["execute_configs"][0]["max_seconds"], 7)
        self.assertTrue(payload["decisions"][0]["snapshot_unavailable"])
        self.assertNotIn("gold", payload["decisions"][0])
        self.assertFalse(self.session.notes_dir.exists())
        self.assertEqual(self.session._recorder.decisions, [])

    def test_life_lost_links_earlier_signal_and_retries_have_separate_files(self) -> None:
        self.session.observe()
        first = self.session._recorder

        def lose_life(paused):
            self.state.update(event_seq=1, last_auto_pause={"reason": "life_lost", "tick": 24})
            self.state["battle"].update(tick=24, lives=19)
            self.client.get_events.return_value = {
                "events": [{"seq": 1, "tick": 22, "type": "enemy_leaked", "data": {"lives_cost": 1}}],
                "last_seq": 1,
            }

        self.client.set_paused.side_effect = lose_life
        self.client.configure_auto_pause.return_value = {}
        self.session.execute()
        self.assertEqual(first.decisions[0]["loss_seqs"], [1])
        original = first.save()
        self.state.update(event_seq=0, last_auto_pause=None)
        self.client.get_events.return_value = {"events": [], "last_seq": 0}
        self.session.observe()
        second = self.session._recorder
        second.started_at = first.started_at
        self.assertNotEqual(original, second.save())
        self.assertEqual(original, first.save())
        self.assertEqual(second.decisions, [])

    def test_receipts_stop_frame_and_leak_window_saved_before_terminal(self) -> None:
        st = self.state
        skill = dict(name="double_strike", kind="active", ready=False, cooldown_remaining=3.5, description="omit")
        st["heroes"][0].update(xp=123, state="idle", skills=[skill])
        st["enemies"] = [dict(st["enemies"][0], id=i, nodes_to_goal=n) for i, n in enumerate([80, 45, 12, 9])]
        st["abilities"][0]["ready"] = True
        self.client.configure_auto_pause.return_value = {"auto_pause_config": {"leak_danger_nodes": 30}}
        leak = dict(seq=1, type="enemy_leaked", wave=7, tick=320, tick_ts=10.67, data={"enemy_id": 3})
        outcome = dict(seq=2, type="game_outcome", tick=320, data={"outcome": {"victory": False}})

        def advance(paused):
            self.assertFalse(paused)
            if st["event_seq"] == 0 and not st["last_auto_pause"]:
                st["battle"].update(tick=300, tick_ts=10, wave_group_number=7)
                st.update(last_auto_pause=dict(reason="leak_danger", tick=300, detail={"enemy_id": 3}),
                          other_pause_reasons=["gold_threshold"])
            else:
                st["battle"].update(tick=320, tick_ts=10.67, lives=0, game_outcome=outcome["data"]["outcome"])
                st.update(event_seq=2, in_battle=False, last_auto_pause=None)
                self.client.get_events.return_value = dict(events=[leak, outcome], last_seq=2)

        self.client.set_paused.side_effect = advance
        args = dict(max_seconds=6, pause_on=["leak_danger"], gold_trigger=300, hero_low_hp=0.35,
                    leak_critical_nodes=12, leak_critical_eta=2.5)
        self.session.execute(**args)
        first = dict(tick=302, tick_ts=10.06667, gold_before=320, gold_after=320, wave=7, event_seq=0)
        second = dict(first, tick=304, tick_ts=10.13333, gold_after=220)
        self.client.request.side_effect = [
            dict(receipt=first, settled=False, settlement="pending", expected_cost=100),
            dict(receipt=second, settled=True, cost=100),
            BridgeCommandError("TOWER_BUSY", "pending", detail={"receipt": dict(second, gold_before=220)}),
        ]
        orders = [{"cmd": "buy_tower_soldier", "holder_id": "5", "soldier": "soldier_elf"},
                  {"cmd": "buy_tower_attack", "holder_id": "6", "attack_index": 1, "x": 200, "y": 300},
                  {"cmd": "buy_tower_soldier", "holder_id": "5"}]
        result = self.session.act(orders)
        self.assertEqual(result["failed_step"], 2)
        self.assertNotIn("receipt", result["results"][0]["data"])
        end, _ = self.session.execute(**args)
        payload = json.loads(Path(end["attribution"]["run_file"]).read_text(encoding="utf-8"))
        self.assertEqual([a["tick"] for a in payload["actions"]], [302, 304, 304])
        self.assertEqual(payload["actions"][0]["settlement"], "pending")
        self.assertEqual(payload["actions"][1]["params"], {k: v for k, v in orders[1].items() if k != "cmd"})
        for k, v in second.items():
            self.assertEqual(payload["actions"][1][k], v)
        self.assertEqual(payload["actions"][2]["error_code"], "TOWER_BUSY")
        expected = dict(args, leak_danger_nodes=None, effective={"leak_danger_nodes": 30})
        self.assertEqual(payload["execute_configs"], [expected])
        warn, terminal = payload["decisions"]
        self.assertEqual(warn["other_pause_reasons"], ["gold_threshold"])
        self.assertEqual(warn["heroes"][0]["xp"], 123)
        self.assertTrue(warn["abilities"][0]["ready"])
        self.assertEqual([x["nodes_to_goal"] for x in warn["threats"]], [9, 12, 45])
        self.assertNotIn("paths", warn)
        self.assertEqual(warn["heroes"][0]["skills"], [dict(name="double_strike", ready=False, cooldown_remaining=3.5)])
        self.assertEqual(terminal["pause_reason"], "game_outcome")
        self.assertEqual(terminal["event_seqs"], [1, 2])
        fact = payload["analysis"]["leak_events"][0]
        self.assertEqual(fact["enemy_id"], 3)
        self.assertEqual(fact["before_loss"], dict(warnings=[0], decisions=[0], actions=[0, 1, 2]))

    def test_same_tick_after_loss_is_excluded_and_replay_does_not_skip_terminal_events(self) -> None:
        server = _MockBridgeServer()
        self.addCleanup(server.close)
        self.session._client = KRBridgeClient(port=server.port)
        self.addCleanup(self.session.close)
        server._push_event("enemy_leaked", {"lives_cost": 1})
        self.session.observe()
        self.session.act([{"cmd": "build_tower", "holder_id": "999"}])
        for _ in range(450):
            server._push_event("wave_start", {})
        server.state["battle"]["game_outcome"] = {"victory": True, "stars": 3}
        result, _ = self.session.observe(since_event_seq=450)
        data = json.loads(Path(result["attribution"]["run_file"]).read_text(encoding="utf-8"))
        self.assertEqual(len(data["events"]), 451)
        self.assertEqual(data["analysis"]["leak_events"][0]["before_loss"]["actions"], [])
        self.assertEqual(result["event_seq"], 1)
        self.assertEqual(len(result["new_events"]), 1)
