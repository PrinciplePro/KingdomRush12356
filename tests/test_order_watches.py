"""Offline failures at the native watch, client and call boundaries."""

import json
import unittest

from tactics.bridge_client import BridgeCommandError
from tests.support.luajit import GAMES
from tests.support.orders import BUILD, UNBLOCK, UPGRADE, battle, queue
from tests.support.reinforcements import HERO, RETREAT, SAFE, SETUP, during_settlement, spec


_OWNER = """
local closed={receive=function() return nil,"closed" end,close=function() end}
local owner={sock=closed,in_buf="",out_buf=""}
local process=bridge.process_line
bridge.process_line=function(line) return process(line,owner) end
local function disconnect(explicit)
    local t=bridge.tracker
    local wait=assert(t.queue_wait)
    bridge.clients={{sock=closed,in_buf="",out_buf=""}}
    poll()
    assert(t.queue_wait==wait and not store.paused)
    bridge.clients={owner}
    poll()
    assert(not t.queue_wait and not t.queue_stop and not t.retreat and not t.reinforcements)
    assert(bridge.auto_pause.gold_threshold==0 and bridge.auto_pause.build_complete==explicit)
    assert(store.paused and t.was_paused and not t.last_auto_pause)
    -- Explicitly release from a new connection to check the remaining native stops.
    assert(bridge.dispatch_request({cmd="set_paused",params={paused=false}},{}).ok)
end
"""


class OrderWatchTests(unittest.TestCase):
    def test_q_uq_disconnect_expires_only_the_owner_threshold(self):
        setup = _OWNER + """
store.player_gold=0
after=function(cmd,p)
    if cmd=="set_paused" and p.pause_guard.initial then
        assert(bridge.auto_pause.gold_threshold==70)
        disconnect(true)
        store.player_gold=300
    end
end
"""
        for gid in GAMES:
            for both in (False, True):
                with self.subTest(game=gid, both=both), battle(setup, gid) as w:
                    result = w.run(BUILD, both=both, pause_on=SAFE + ["build_complete"], max_seconds=1)
                    self.assertEqual(result["stop_reason"], "max_run_seconds")
                    self.assertFalse(w.actions)
                    self.assertEqual(result["standing_orders"]["remaining"], [BUILD])

    def test_disconnect_removes_borrowed_completion_only(self):
        setup = _OWNER + """
after=function(cmd,p)
    if cmd=="set_paused" and not p.pause_guard.initial then
        assert(bridge.auto_pause.build_complete)
        disconnect(not p.pause_guard.borrow_build)
    end
end
"""
        for both in (False, True):
            for explicit in (False, True):
                with self.subTest(both=both, explicit=explicit), battle(setup) as w:
                    result = w.run(BUILD, UPGRADE, both=both, pause_on=SAFE + ["build_complete"] * explicit)
                    self.assertEqual(result["stop_reason"], "build_complete" if explicit else "max_run_seconds")
                    self.assertFalse(w.sent("upgrade_tower"))

    def test_running_read_and_other_client_drain_do_not_clear_watches(self):
        setup = SETUP + HERO + _OWNER + """
store.player_gold=0
advance=function() store.lives=19 end
local function check_reads(running)
    local t=bridge.tracker
    local r,w,q=t.retreat,t.reinforcements,t.queue_wait or t.queue_stop
    assert(r and w and q and r.owner==owner and w.owner==owner and q.owner==owner)
    local req={cmd="get_events",params={since_seq=0}}
    assert(bridge.dispatch_request(req,{}).ok)
    assert(bridge.dispatch_request({cmd="get_state"},owner).ok)
    if running then assert(bridge.dispatch_request(req,owner).ok) end
    assert(r==t.retreat and w==t.reinforcements and q==(t.queue_wait or t.queue_stop))
end
after=function(cmd,p)
    if cmd=="set_paused" then check_reads(true) end
    if cmd=="get_state" and p.poll_epoch then check_reads(false) end
    if cmd=="get_events" and store.tick>300 then
        local t=bridge.tracker
        assert(not t.queue_wait and not t.queue_stop and not t.retreat and not t.reinforcements)
    end
end
"""
        with battle(setup) as w:
            result = w.session.execute(standing_orders=[RETREAT, spec(), queue(BUILD)], pause_on=SAFE, max_seconds=1)[0]
            self.assertEqual(result["stop_reason"], "life_lost")
            self.assertFalse(w.actions)

    def test_watch_fault_stops_and_services_socket_with_all_native_reasons(self):
        # Exercise update() through a simulated socket. An outer pcall alone
        # used to lose every receive and every deadline for all 120 frames.
        setup = SETUP + """
store.player_gold=0
advance=nil
local reads,reply=0,nil
local sock={
    receive=function()
        reads=reads+1
        return nil,"timeout",'{"cmd":"get_state","params":{"reinforcement_probe":true}}\\n'
    end,
    send=function(_,s) reply=_REAL_JSON.decode(s); return #s end,
}
after=function(cmd,p)
    if cmd~="set_paused" or not p.pause_guard.initial then return end
    bridge.clients={{sock=sock,in_buf="",out_buf=""}}
    for i=1,120 do
        simulation.do_tick()
        if i==FAULT_AT then
            STIMULUS
            btn.is_disabled=function(self)
                if SINGLE_FRAME then self.is_disabled=nil end
                error("injected watch fault")
            end
        end
        bridge:update(store.tick_length)
        if store.paused then break end
    end
    assert(store.paused and reads==FAULT_AT,store.tick..":"..reads)
    assert(reply.ok and reply.data.paused and reply.data.standing_order_error.code=="WATCH_ERROR")
    assert(not bridge.tracker.reinforcements and not bridge.tracker.queue_wait)
    assert(bridge.auto_pause.gold_threshold==0)
    poll()
    assert(store.paused and not bridge.tracker.reinforcements and #spawned==0)
    bridge.clients={}
end
"""
        for gid in GAMES:
            for frame, stimulus, reason in (
                (1, "", "standing_order_error"),
                (1, "enemy(kind,P:get_end_node(1)-2)", "leak_danger"),
                (32, "", "max_run_seconds"),
            ):
                # Use an exact power-of-two tick for the deadline case.
                case = setup.replace("FAULT_AT", str(frame)).replace("STIMULUS", stimulus)
                if frame == 32:
                    case += "store.tick_length=1/32\n"
                for single in (True, False):
                    with self.subTest(game=gid, reason=reason, single=single), \
                            battle(case.replace("SINGLE_FRAME", str(single).lower()), gid) as w:
                        result = w.session.execute(standing_orders=[spec(gid), queue(BUILD)],
                                                   pause_on=SAFE, max_seconds=1)[0]
                        self.assertEqual(result["stop_reason"], reason)
                        report = result["standing_orders"]
                        self.assertEqual(report["handoff"], "WATCH_ERROR")
                        self.assertIn("injected watch fault", report["standing_order_error"]["message"])
                        self.assertFalse(w.actions)
                        self.assertEqual(len(w.guards), 1)
                        if reason != "standing_order_error":
                            self.assertIn("standing_order_error", report["other_pause_reasons"])

    def test_fault_cannot_force_pause_if_the_slot_changes_inside_the_watch(self):
        setup = SETUP + """
advance=nil
after=function(cmd,p)
    if cmd~="set_paused" or not p.pause_guard.initial then return end
    btn.is_disabled=function()
        storage.active_slot_idx=SLOT
        error("slot changed inside watch")
    end
    simulation.do_tick()
    poll()
    assert(not store.paused and not bridge.tracker.reinforcements)
    -- Return to the disposable fixture slot. The failed watch must stay retired.
    storage.active_slot_idx=3
    btn.is_disabled=nil
    block_unit()
end
"""
        for slot in ("2", "nil", '"3"'):
            with self.subTest(slot=slot), battle(setup.replace("SLOT", slot)) as w:
                result = w.session.execute(standing_orders=[spec()], pause_on=SAFE, max_seconds=1)[0]
                self.assertEqual(result["stop_reason"], "max_run_seconds")
                self.assertEqual(result["standing_orders"]["handoff"], "WATCH_ERROR")
                self.assertFalse(w.actions)

    def test_watch_exception_during_settlement_preserves_purchase_and_stops_queue(self):
        setup = SETUP + "advance=nil\n" + during_settlement("""
btn.is_disabled=function() error("settlement watch fault") end
""")
        for gid in GAMES:
            with self.subTest(game=gid), battle(setup, gid) as w:
                second = dict(BUILD, holder_id="02")
                result = w.session.execute(standing_orders=[spec(gid), queue(BUILD, second)],
                                           pause_on=SAFE, max_seconds=1)[0]
                report = result["standing_orders"]
                self.assertEqual(report["handoff"], "WATCH_ERROR")
                self.assertEqual(report["remaining"], [second])
                self.assertEqual(report["resumes"], 0)
                self.assertIn("standing_order_error", report["other_pause_reasons"])
                self.assertEqual(len(w.actions), 1)
                self.assertTrue(w.actions[0]["ok"])
                self.assertIn("standing_order_error", w.actions[0]["receipt"]["other_pause_reasons"])

    def test_pre_write_watch_exception_vetoes_purchase_and_resume(self):
        setup = SETUP + """
advance=nil
before=function(cmd,p)
    if cmd=="build_tower" then
        btn.is_disabled=function() error("pre-write fault") end
    end
end
after=function(cmd)
    if cmd=="build_tower" then
        assert(store.paused and store.player_gold==300 and not a.tower.upgrade_to)
        assert(not bridge.tracker.reinforcements and not bridge.tracker.queue_stop)
    end
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.session.execute(standing_orders=[spec(), queue(BUILD)], pause_on=SAFE, max_seconds=1)
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            detail = caught.exception.detail
            self.assertTrue(detail["write_rejected"])
            self.assertEqual(detail["standing_order_error"]["code"], "WATCH_ERROR")
            self.assertIn("standing_order_error", detail["receipt"]["other_pause_reasons"])
            self.assertNotIn("head_unconfirmed", detail["standing_orders"])
            self.assertEqual(len(w.guards), 1)

    def test_direct_nil_client_normal_exit_and_change_of_battle_clear_watches(self):
        for change in ("", "store.restart_count=1", "store.level_idx=3"):
            setup = SETUP + HERO + """
store.player_gold=0
advance=function(i)
    if i==1 then CHANGE end
    if i==2 then
        local t=bridge.tracker
        if store.level_idx~=2 or store.restart_count then
            assert(not t.queue_wait and not t.retreat and not t.reinforcements)
            assert(bridge.auto_pause.gold_threshold==0)
        else
            assert(t.queue_wait and t.retreat and t.reinforcements)
        end
        store.lives=19
        advance=nil
    end
end
after=function(cmd)
    if cmd=="get_events" and store.tick>300 then
        local t=bridge.tracker
        assert(not t.queue_wait and not t.queue_stop and not t.retreat and not t.reinforcements)
    end
end
""".replace("CHANGE", change)
            with self.subTest(change=change), battle(setup) as w:
                result = w.session.execute(standing_orders=[RETREAT, spec(), queue(BUILD), UNBLOCK],
                                           pause_on=SAFE, max_seconds=1)[0]
                self.assertEqual(result["stop_reason"], "battle_changed" if change else "life_lost")
                self.assertFalse(w.actions)
                result = w.session.execute(pause_on=SAFE, max_seconds=1)[0]
                self.assertEqual(result["stop_reason"], "max_run_seconds")

    def test_early_handoff_before_next_update_retires_all_private_watches(self):
        for change, reason in (("", "paused"), ("gui.notiview.hidden=false", "notification_open"),
                               ("store.game_outcome={victory=false}", "game_outcome")):
            setup = SETUP + HERO + """
store.player_gold=0
after=function(cmd,p)
    if cmd=="set_paused" then
        assert(bridge.tracker.queue_wait)
        store.paused=true
        CHANGE
    end
end
""".replace("CHANGE", change)
            with self.subTest(reason=reason), battle(setup) as w:
                result = w.session.execute(standing_orders=[RETREAT, spec(), queue(BUILD)],
                                           pause_on=SAFE, max_seconds=1)[0]
                self.assertEqual(result["stop_reason"], reason)
                self.assertFalse(w.actions)
                data = json.loads(w.exchange('{"cmd":"get_state","params":{"retreat_probe":true}}'))["data"]
                self.assertEqual(data["auto_pause_config"]["gold_threshold"], 0)
                self.assertNotIn("retreat_hit", data)
                self.assertNotIn("retreat_rally", data)

    def test_lua_encode_failure_retires_retreat_and_reinforcements(self):
        setup = SETUP + HERO + """
advance=function(i) if i==1 then h.health.hp=30; block_unit() end end
local encode=_REAL_JSON.encode
_REAL_JSON.encode=function(obj)
    if obj.data and obj.data.action=="move_hero" then error("injected encode failure") end
    return encode(obj)
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.session.execute(standing_orders=[RETREAT, spec(), queue(BUILD)], pause_on=SAFE, max_seconds=1)
            self.assertEqual(caught.exception.code, "ENCODE_ERROR")
            data = w.exchange('{"cmd":"get_state","params":{"retreat_probe":true,"reinforcement_probe":true}}')
            state = json.loads(data)["data"]
            self.assertNotIn("retreat_hit", state)
            self.assertNotIn("reinforcement", state)
            self.assertFalse(w.sent("cast_ability"))
