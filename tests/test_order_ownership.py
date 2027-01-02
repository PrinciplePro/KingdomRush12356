"""Offline native bridge arbitration with independent Lua connection objects."""

import unittest
from itertools import combinations

from tactics.bridge_client import BridgeCommandError
from tests.support.luajit import GAMES
from tests.support.orders import BLOCK, BLOCK_SETUP, BUILD, UNBLOCK, battle, queue
from tests.support.reinforcements import HERO, POINTS, RETREAT, SAFE, SETUP, spec


_CLIENTS = """
local owner={sock={receive=function() return nil,"closed" end,close=function() end},in_buf="",out_buf=""}
local other={}
local process=bridge.process_line
bridge.process_line=function(line) return process(line,owner) end
local function foreign(cmd,p)
    return bridge.dispatch_request({id=172,cmd=cmd,params=p},other)
end
local function disconnect()
    bridge.clients={owner}
    poll()
    assert(#bridge.clients==0)
end
"""


# Interleave B's reads, ACK, plain writes and copies of A's guarded requests
# inside a real call from TacticalSession. The stopped frame must remain A's
# even while A fetches a new board or drains an event page before the final ACK.
_CONFLICTS = _CLIENTS + """
local active,last_guard,checks=false,nil,0
local function reject(cmd,p,expected)
    local r=foreign(cmd,p)
    assert(not r.ok and r.id==172 and r.error.code==expected,cmd.." expected "..expected)
end
local function check_owner()
    local t,log=bridge.tracker,bridge.event_log
    local lap,other_reasons,ack=t.last_auto_pause,t.other_pause_reasons,log.acked_seq
    local paused,tick,gold=store.paused,store.tick,store.player_gold
    assert(foreign("ping").ok and foreign("get_state").ok and foreign("get_events",{since_seq=0}).ok)
    reject("get_events",{ack_seq=log.next_seq-1,since_seq=log.next_seq-1,event_epoch=log.epoch,limit=0},"ORDER_BUSY")
    reject("set_paused",{paused=not paused},"ORDER_BUSY")
    reject("configure_auto_pause",{clear_last=true,enabled=false},"ORDER_BUSY")
    reject("restart_level",{},"ORDER_BUSY")
    reject("build_tower",{holder_id="02",template="tower_build_archer"},"ORDER_BUSY")
    assert(t.last_auto_pause==lap and t.other_pause_reasons==other_reasons and log.acked_seq==ack)
    assert(store.paused==paused and store.tick==tick and store.player_gold==gold and not bridge.pending_restart)
    checks=checks+1
end
before=function(cmd,p)
    if p.pause_guard then
        assert(active)
        reject(cmd,p,"STALE_PAUSE")
        last_guard={cmd=cmd,params=p}
    end
end
after=function(cmd,p)
    if cmd=="configure_auto_pause" and p.queue_guard then
        active=true
        reject(cmd,p,"ORDER_BUSY")
        check_owner()
    elseif active and (p.pause_guard or (cmd=="get_state" and p.poll_epoch)) then
        check_owner()
    elseif active and cmd=="get_events" and not p.ack_seq and p.since_seq<bridge.event_log.next_seq-1 then
        check_owner()
    elseif cmd=="ping" then
        assert(checks>=3 and last_guard)
        assert(foreign("set_paused",{paused=true}).ok)
        reject(last_guard.cmd,last_guard.params,"STALE_PAUSE")
    end
end
"""


class OrderOwnership(unittest.TestCase):
    def test_all_fifteen_scopes_cover_configuration_stops_and_resumes(self):
        for game in GAMES:
            x, y = POINTS[game]
            options = {"H": dict(RETREAT, to=dict(x=x, y=y)), "R": spec(game), "Q": queue(BUILD), "U": UNBLOCK}
            for size in range(1, 5):
                for keys in combinations("UQHR", size):
                    orders = [options[key] for key in keys]
                    setup = SETUP + HERO
                    if game == "kr1" and "U" in keys:
                        setup += BLOCK
                    setup += """
local prior=advance
advance=function(i)
    if prior then prior(i) end
    if store.player_gold==300 then h.health.hp=30; block_unit(); advance=nil end
end
"""
                    with self.subTest(game=game, orders=keys), battle(setup + _CONFLICTS, game) as w:
                        result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=orders)[0]
                        self.assertEqual(result["stop_reason"], "max_run_seconds")
                        expected = size - int("U" in keys and game != "kr1")
                        report = result["standing_orders"]
                        self.assertEqual((len(report["executed"]), report["resumes"]), (expected, int(bool(expected))))
                        w.session._client.ping()  # Assert that B can now write.

    def test_take_block_owns_the_frame_before_any_unpause(self):
        setup = SETUP + HERO + BLOCK_SETUP + """
advance=function(i) if i==177 then block(c) end end
""" + _CONFLICTS
        for extra in ([], [queue(BUILD), RETREAT, spec()]):
            with self.subTest(extra=extra), battle(setup) as w:
                stop = w.session.execute(max_seconds=6, pause_on=["tower_blocked"])[0]
                self.assertEqual(stop["battle"]["tick"], 540)
                w.calls.clear()
                result = w.session.execute(max_seconds=3, pause_on=SAFE, standing_orders=[UNBLOCK, *extra])[0]
                self.assertTrue(w.sent("configure_auto_pause")[0]["queue_guard"]["take_block"])
                self.assertEqual((w.actions[0]["cmd"], w.actions[0]["trigger_tick"]), ("click_entity", 540))
                self.assertEqual(result["stop_reason"], "max_run_seconds")
                w.session._client.ping()

    def test_nil_owner_is_distinct_from_an_unowned_bridge(self):
        with battle(_CONFLICTS + "owner=nil") as w:
            result = w.run(BUILD)
            self.assertEqual(len(result["standing_orders"]["executed"]), 1)
            w.session._client.ping()

    def test_released_guard_is_invalid_on_the_same_frame_and_connection(self):
        setup = BLOCK + _CLIENTS + """
local lap
before=function(cmd,p)
    if cmd~="click_entity" then return end
    lap=assert(bridge.tracker.last_auto_pause)
    assert(lap.reason=="tower_blocked" and lap.tick==store.tick)
    -- Drain an empty final page on A. The former guard still matches every
    -- frame field, but it no longer belongs to a live call.
    local req={cmd="get_events",params={since_seq=bridge.event_log.next_seq-1}}
    assert(bridge.dispatch_request(req,owner).ok)
end
after=function(cmd)
    if cmd~="click_entity" then return end
    assert(store.tick==lap.tick and store.paused and c.tower.blocked and bridge.tracker.last_auto_pause==lap)
    assert(foreign("set_paused",{paused=true}).ok)
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.session.execute(max_seconds=3, standing_orders=[UNBLOCK])
            self.assertEqual(caught.exception.code, "STALE_PAUSE")
            self.assertTrue(caught.exception.detail["write_rejected"])
            self.assertEqual(len(w.guards), 1)
            self.assertEqual([a["ok"] for a in w.actions], [False])

    def test_invalid_configuration_cannot_claim_the_bridge(self):
        setup = _CLIENTS + """
before=function(cmd,p)
    if cmd~="configure_auto_pause" then return end
    local empty={}
    for k,v in pairs(p.queue_guard) do empty[k]=v end
    empty.purchase_queue,empty.unblock,empty.head=false,false,nil
    for _,guard in ipairs({false,empty}) do
        local r=foreign("configure_auto_pause",{queue_guard=guard,guard_epoch=p.guard_epoch,
            enabled=true,clear_last=true,max_run_seconds=1})
        assert(not r.ok and r.error.code=="INVALID_PARAMS","invalid owner configuration accepted")
    end
end
"""
        with battle(setup) as w:
            result = w.run(BUILD)
            self.assertEqual([a["cmd"] for a in w.actions], ["build_tower", "set_paused"])
            self.assertEqual(result["stop_reason"], "max_run_seconds")

    def test_final_ack_releases_owner_when_an_event_arrives_after_the_last_page(self):
        setup = _CLIENTS + """
advance=function() store.lives=19 end
before=function(cmd,p)
    if cmd~="get_events" or not p.ack_seq or store.tick==300 then return end
    before=nil
    local log=bridge.event_log
    assert(p.ack_seq==log.next_seq-1)
    c.tower.destroy=true
    require("hump.signal").emit("tower-removed",c)
    assert(log.next_seq==p.ack_seq+2)
    local r=foreign("get_events",p)
    assert(not r.ok and r.error.code=="ORDER_BUSY")
end
after=function(cmd)
    if cmd=="ping" then
        assert(foreign("set_paused",{paused=true}).ok,"unreleased owner after final ACK")
    end
end
"""
        with battle(setup) as w:
            result = w.session.execute(max_seconds=1, standing_orders=[UNBLOCK])[0]
            self.assertEqual(result["stop_reason"], "life_lost")
            w.session._client.ping()
            events = w.session.observe()[0]["new_events"]
            self.assertEqual([e["type"] for e in events], ["tower_destroyed"])

    def test_foreign_writes_fail_before_first_release(self):
        for command, params in (("set_paused", "{paused=false}"), ("configure_auto_pause", "{enabled=false}"),
                                ("build_tower", '{holder_id="01",template="tower_build_archer"}'),
                                ("get_events", "{ack_seq=0,since_seq=0,event_epoch=bridge.event_log.epoch}")):
            setup = _CLIENTS + f"""
after=function(cmd)
    if cmd=="configure_auto_pause" then
        local r=foreign("{command}",{params})
        assert(not r.ok and r.error.code=="ORDER_BUSY" and r.id==172,"foreign {command} was not rejected")
        assert(store.paused and store.tick==300 and store.player_gold==300 and bridge.auto_pause.enabled)
    end
end
"""
            with self.subTest(command=command), battle(setup) as w:
                result = w.session.execute(max_seconds=1, standing_orders=[UNBLOCK])[0]
                self.assertEqual(result["stop_reason"], "max_run_seconds")
                self.assertFalse(w.actions)

    def test_running_owner_disconnect_pauses_without_forging_an_alert(self):
        setup = _CLIENTS + """
after=function(cmd)
    if cmd=="set_paused" then
        assert(not store.paused)
        disconnect()
        assert(store.paused and bridge.tracker.was_paused,"disconnect did not pause")
        assert(not bridge.tracker.last_auto_pause)
    end
end
"""
        for game in GAMES:
            for orders in (None, [], [UNBLOCK]):
                with self.subTest(game=game, orders=orders), battle(setup, game) as w:
                    result = w.session.execute(max_seconds=1, standing_orders=orders)[0]
                    self.assertEqual((result["stop_reason"], result["battle"]["tick"]), ("paused", 300))
                    self.assertFalse(w.actions)

    def test_disconnect_after_lost_unpause_reply_still_stops_the_advance(self):
        setup = SETUP + HERO + _CLIENTS + """
store.player_gold=0
local encode=_REAL_JSON.encode
_REAL_JSON.encode=function(reply)
    if reply.data and reply.data.receipt and reply.data.paused==false then error("lost unpause") end
    return encode(reply)
end
after=function(cmd)
    if cmd~="set_paused" then return end
    local t=bridge.tracker
    assert(not store.paused and not t.queue_wait and not t.retreat and not t.reinforcements)
    local busy=foreign("configure_auto_pause",{enabled=false})
    assert(not busy.ok and busy.error.code=="ORDER_BUSY","retired run lost EOF protection")
    disconnect()
    assert(store.paused and t.was_paused and not t.last_auto_pause)
    assert(foreign("set_paused",{paused=true}).ok)
end
"""
        with battle(setup) as w:
            with self.assertRaises(BridgeCommandError) as caught:
                w.session.execute(max_seconds=1, pause_on=SAFE, standing_orders=[queue(BUILD), RETREAT, spec()])
            self.assertEqual(caught.exception.code, "ENCODE_ERROR")
            self.assertEqual(len(w.guards), 1)
            self.assertFalse(w.actions)

    def test_disconnect_cannot_pause_outside_live_writable_battle(self):
        for change in ("storage.active_slot_idx=1", "storage.active_slot_idx=2", "storage.active_slot_idx=nil",
                       'storage.active_slot_idx="3"', "gui.pauseview.hidden=false", "gui.notiview.hidden=false",
                       "gui.manual_gui_hide=true", "store.game_outcome={victory=true}", "store.restart_count=1",
                       "store.level_idx=3", "director.active_item={}",
                       "game.store=setmetatable({paused=false},{__index=store})"):
            setup = _CLIENTS + f"""
after=function(cmd)
    if cmd~="set_paused" then return end
    {change}
    disconnect()
    assert(not store.paused and not game.store.paused and not bridge.tracker.last_auto_pause,
           "unsafe disconnect pause")
    -- Restore the offline fixture and stop it by hand for a final read.
    storage.active_slot_idx=3
    gui.pauseview.hidden,gui.notiview.hidden,gui.manual_gui_hide=true,true,false
    store.game_outcome,store.paused=nil,true
    director.active_item,game.store=game,store
    assert(foreign("set_paused",{{paused=true}}).ok)
end
"""
            with self.subTest(change=change), battle(setup) as w:
                w.session.execute(max_seconds=1, standing_orders=[UNBLOCK])
                self.assertFalse(w.actions)

    def test_paused_owner_disconnect_preserves_the_existing_stop(self):
        setup = _CLIENTS + """
after=function(cmd,p)
    if cmd~="get_state" or not p.poll_epoch then return end
    local lap=assert(bridge.tracker.last_auto_pause)
    assert(store.paused and lap.reason=="max_run_seconds")
    disconnect()
    assert(store.paused and bridge.tracker.last_auto_pause==lap)
    assert(foreign("set_paused",{paused=true}).ok)
end
"""
        with battle(setup) as w:
            result = w.session.execute(max_seconds=1, standing_orders=[UNBLOCK])[0]
            self.assertEqual(result["stop_reason"], "max_run_seconds")
            self.assertFalse(w.actions)

    def test_manual_unpause_after_handoff_has_no_disconnect_authority(self):
        setup = _CLIENTS + """
after=function(cmd,p)
    if cmd=="ping" then
        assert(bridge.dispatch_request({cmd="set_paused",params={paused=false}},owner).ok)
        disconnect()
        assert(not store.paused,"disconnect affected a subsequent manual advance")
    end
end
"""
        for orders in (None, [UNBLOCK], [queue(BUILD)]):
            with self.subTest(orders=orders), battle(setup) as w:
                result = w.session.execute(max_seconds=1, standing_orders=orders)[0]
                self.assertEqual(result["stop_reason"], "max_run_seconds")
                w.session._client.ping()
