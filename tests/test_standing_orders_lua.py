"""Exercise pause, click and resume handlers with synthetic and native tower blockers."""

import unittest

from tactics.bridge_client import BridgeCommandError
from tactics.executor import Executor, TowerUnblock
from tests.support.luajit import GAMES, SPRITE_FRAMES, native


_UNBLOCK_GUARDS = """
local function board()
    return call("get_state",{order_probe=true})
end
local initial=board()
local epoch=initial.event_epoch
local function start_run(seconds)
    local guard={initial=true, epoch=epoch, tick=store.tick, tick_ts=store.tick_ts, lives=store.lives,
                 event_seq=initial.event_seq, unblock=true, purchase_queue=false, max_run_seconds=seconds}
    local opts={enabled=true, guard_epoch=epoch, clear_last=true, tower_blocked=true, max_run_seconds=seconds,
                queue_guard=guard}
    guard.previous_others={}
    assert(call("configure_auto_pause",opts).guarded_pause)
    return call("set_paused",{paused=false, pause_guard=guard})
end
local function stop_guard(state)
    return {epoch=epoch, tick=store.tick, tick_ts=store.tick_ts, lives=store.lives, reason="tower_blocked",
            pause_tick=state.last_auto_pause.tick, event_seq=state.event_seq, unblock=true,
            purchase_queue=false, gold_stop=false, build_stop=false, other_pause_reasons={}}
end
"""

_GUARDED = _UNBLOCK_GUARDS + """
assert(send("configure_auto_pause", {guard_epoch=epoch+1}).error.code=="STALE_PAUSE")
local start = start_run(2)
local mod = {id=501, template_name="mod_jt_tower", required_clicks=3, ui={can_click=true},
             modifier={target_id=10, ts=store.tick_ts, duration=4}}
local tower = {id=10, template_name="tower_archer_1", pos={x=200, y=300},
               tower={type="archer", level=1, holder_id="09", blocked=true, block_count=1},
               ui={can_click=false, click_proxies={mod}}}
store.entities[10],store.entities[501] = tower,mod
tick()
bridge:update(1/30)
assert(not bridge.last_error,bridge.last_error)
local stop = board()
assert(store.paused and stop.last_auto_pause.reason=="tower_blocked")
local guard = stop_guard(stop)
guard.tower_id,guard.holder_id=10,"09"
local params = {entity_id=501, clicks=3, pause_guard=guard}
local function reject(code)
    local r = send("click_entity",params)
    assert(not r.ok and r.error.code==code, _REAL_JSON.encode(r))
    assert(store.tick==guard.tick and not mod.ui.clicked)
end
tower.ui.click_proxies={}
local timed = board()
assert(timed.towers[1].block_info.clickable==false)
reject("NOT_INTERACTABLE")
tower.ui.click_proxies={mod}
store.paused=false
reject("STALE_PAUSE")
store.paused=true
bridge.tracker.other_pause_reasons={"leak_danger"}
reject("STALE_PAUSE")
bridge.tracker.other_pause_reasons=nil
gui.notiview.hidden=false
reject("STALE_PAUSE")
gui.notiview.hidden=true
guard.epoch=epoch+1
reject("STALE_PAUSE")
guard.epoch=epoch
local storage = require("storage")
storage.active_slot_idx=1
reject("SLOT_1_PROTECTED")
storage.active_slot_idx=3
local count=0
simulation.do_tick=function()
    assert(store.paused)
    tick()
    if mod.ui.clicked then count=count+1; mod.ui.clicked=nil end
    if count==3 then
        tower.tower.blocked=false
        tower.ui.click_proxies={}
        store.entities[501]=nil
    end
end
local click = call("click_entity",params)
assert(click.clicks_applied==3 and click.pulse_ticks==5 and not click.target_tower_blocked and store.paused)
bridge:update(1/30)
local after = board()
local resume = {paused=false, pause_guard=stop_guard(after)}
resume.pause_guard.max_run_seconds=2+start.receipt.tick_ts-click.receipt.tick_ts
local function no_resume(code)
    local r = send("set_paused",resume)
    assert(not r.ok and r.error.code==code and store.paused, _REAL_JSON.encode(r))
    assert(bridge.auto_pause.max_run_seconds==2 and bridge.tracker.last_auto_pause)
end
storage.active_slot_idx=2
no_resume("SLOT_3_REQUIRED")
storage.active_slot_idx=3
bridge.tracker.other_pause_reasons={"hero_died"}
no_resume("STALE_PAUSE")
bridge.tracker.other_pause_reasons=nil
resume.pause_guard.event_seq=guard.event_seq+1
no_resume("STALE_PAUSE")
resume.pause_guard.event_seq=guard.event_seq
local resumed=call("set_paused",resume)
assert(not store.paused and not bridge.tracker.last_auto_pause)
assert(bridge.auto_pause.max_run_seconds==resume.pause_guard.max_run_seconds)
assert(send("set_paused",resume).error.code=="STALE_PAUSE")
for i=1,61 do
    tick()
    bridge:update(1/30)
    if store.paused then break end
end
assert(store.paused and bridge.tracker.last_auto_pause.reason=="max_run_seconds")
assert(store.tick==360 or store.tick==361)
return _REAL_JSON.encode({start=start,stop=stop,timed=timed,click=click,after=after,resumed=resumed,
                          click_params=params,resume_params=resume})
"""


class NativeStandingOrders(unittest.TestCase):
    def test_pause_boundaries_receipts_and_budget_across_three_titles(self):
        for game in GAMES:
            with self.subTest(game=game):
                rows = native(game, _GUARDED)
                executor = Executor(TowerUnblock(type="tower_unblock"))
                executor.start(rows["start"], 2)
                cmd, params = executor.next_step(rows["stop"], "tower_blocked")
                self.assertEqual((cmd, params), ("click_entity", rows["click_params"]))
                executor.accept(cmd, rows["click"])
                cmd, params = executor.next_step(rows["after"], "tower_blocked")
                self.assertEqual(cmd, "set_paused")
                self.assertAlmostEqual(params["pause_guard"].pop("max_run_seconds"),
                                       rows["resume_params"]["pause_guard"].pop("max_run_seconds"))
                self.assertEqual(params, rows["resume_params"])
                executor.accept(cmd, rows["resumed"])
                self.assertEqual(executor.resumes, 1)
                timed = Executor(TowerUnblock(type="tower_unblock"))
                timed.start(rows["start"], 2)
                self.assertIsNone(timed.next_step(rows["timed"], "tower_blocked"))
                self.assertEqual(timed.handoff, "not_clickable")


# Use the installed update coroutines and animation data. The offline VM supplies
# the driver, while the bridge runs the same pause, click and resume handlers.
_NATIVE = "store.tick_length=1/60\n" + SPRITE_FRAMES + _UNBLOCK_GUARDS + """
local start = start_run(30)
local scripts = {}
local function add_tower(n)
    local tower = spawn("tower_archer_1")
    tower.tower.holder_id = string.format("%02d",n)
    tower.pos = {x=200+n*40, y=300}
    return tower
end
local function block(tower, name)
    local mod = spawn(name)
    mod.pos = tower.pos
    mod.modifier.target_id, mod.modifier.ts = tower.id, store.tick_ts
    scripts[mod] = coroutine.create(mod.main_script.update)
    return mod
end
simulation.queue_remove_entity = function(self,e) store.entities[e.id]=nil end
simulation.do_tick = function()
    tick()
    for m,co in pairs(scripts) do
        local ok,err = coroutine.resume(co,m,store)
        assert(ok,err)
        if coroutine.status(co)=="dead" then
            scripts[m]=nil
        else
            frames(m)
        end
    end
end
local function poll()
    bridge:update(store.tick_length)
    assert(not bridge.last_error,bridge.last_error)
end
local function advance(until_done)
    for i=1,900 do
        assert(not store.paused,"unexpected pause at "..store.tick)
        simulation.do_tick()
        poll()
        if until_done() then return end
    end
    error("native phase did not finish")
end
local function click(tower,mod,state)
    local guard = stop_guard(state)
    guard.tower_id,guard.holder_id=tower.id,tower.tower.holder_id
    local params = {entity_id=mod.id, clicks=mod.required_clicks, pause_guard=guard}
    return params,call("click_entity",params)
end
local function resume(state)
    local left = start.receipt.tick_ts + 30 - store.tick_ts
    local params = {paused=false,pause_guard=stop_guard(state)}
    params.pause_guard.max_run_seconds=left
    local reply = call("set_paused",params)
    assert(not store.paused and bridge.auto_pause.max_run_seconds==left)
    return params,reply
end
"""

_UNBLOCK = """
local towers = {}
for n=1,count do towers[n]=add_tower(n) end
local function run(n)
    local mods = {}
    for i=1,n do mods[i]=block(towers[i], name) end
    if name=="mod_jt_tower" then
        -- First observation after the native delay for proxy registration.
        for i=1,120 do
            simulation.do_tick()
            if (towers[1].ui.click_proxies or {})[1]==mods[1] then break end
        end
    end
    advance(function() return store.paused end)
    local state = board()
    local lap = state.last_auto_pause
    assert(lap.reason=="tower_blocked",lap.reason)
    local rows = {stop=state, clicks={}}
    for i,m in ipairs(mods) do
        local params,reply = click(towers[i],m,state)
        assert(reply.target_tower_releasing and reply.target_tower_blocked and not reply.still_clickable)
        assert(store.paused and not next(towers[i].ui.click_proxies))
        assert(m.render.sprites[1].name==(name=="mod_veznan_tower" and "remove" or "end"))
        poll()
        state = board()
        rows.clicks[i] = {params=params,reply=reply,after=state}
    end
    rows.resume_params,rows.resumed = resume(state)
    advance(function() return not next(scripts) end)
    assert(not store.paused and not next(bridge.tracker.blocked_towers))
    for i=1,n do assert(not towers[i].tower.blocked) end
    assert(board().event_seq==state.event_seq)
    return rows
end
local first=run(count)
local second=run(1)
return _REAL_JSON.encode({start=start, stops={first,second}})
"""

_STAGGERED = """
local a,b=add_tower(1),add_tower(2)
local first=block(a,"mod_veznan_tower")
for i=1,offset do simulation.do_tick(); poll() end
local second=block(b,"mod_veznan_tower")
advance(function() return store.paused end)
local stop=board()
local params, reply=click(a,first,stop)
if repoll then poll() end
local after=board()
local rows={start=start,stop=stop,params=params,reply=reply,after=after,second=second.id}
if not b.tower.blocked then
    rows.resume_params,rows.resumed=resume(after)
    advance(function() return store.paused end)
    rows.next=board()
    assert(a.tower.blocked and b.tower.blocked)
end
return _REAL_JSON.encode(rows)
"""

_TIMEOUT = """
local tower = add_tower(1)
local mod = block(tower, "mod_veznan_tower")
-- Observe a native timeout without submitting clicks or a resume.
for i=1,900 do
    simulation.do_tick()
    if mod.render.sprites[1].name==phase then break end
end
assert(mod.render.sprites[1].name==phase and mod.ui.can_click)
if phase=="hold" then
    assert(tower.ui.click_proxies[1]==mod)
else
    assert(not next(tower.ui.click_proxies))
end
poll()
local state = board()
assert(store.paused and state.last_auto_pause.reason=="tower_blocked")
assert(state.towers[1].block_info.clickable==false and state.towers[1].block_info.releasing==nil)
for _,item in ipairs(state.interactables or {}) do assert(item.id~=mod.id) end
local before=store.tick
assert(send("click_entity",{entity_id=mod.id}).error.code=="NOT_INTERACTABLE")
assert(send("click_entity",{holder_id=tower.tower.holder_id}).error.code=="NOT_CLICKABLE")
assert(store.paused and store.tick==before and not mod.ui.clicked)
return _REAL_JSON.encode({start=start,stop=state})
"""

_LATE_CLICK = """
local tower = add_tower(1)
local mod = block(tower,"mod_veznan_tower")
local sprite = mod.render.sprites[1]
local opened
for i=1,600 do
    simulation.do_tick()
    if sprite.name=="preHold" then
        opened=opened or store.tick_ts
        if store.tick_ts-opened>=mod.click_time-2*store.tick_length then break end
    end
end
assert(sprite.name=="preHold")
poll()
local stop = board()
assert(store.paused and stop.last_auto_pause.reason=="tower_blocked")
local params,reply=click(tower,mod,stop)
assert(store.paused and sprite.name=="hold" and tower.ui.click_proxies[1]==mod)
assert(reply.early_stopped and reply.target_tower_blocked and reply.target_tower_releasing==nil)
assert(board().towers[1].block_info.releasing==nil)
return _REAL_JSON.encode({start=start,stop=stop,params=params,reply=reply})
"""

_TIMED = """
local tower=add_tower(1)
if KR_GAME=="kr2" then
    local tentacle=spawn("leviathan_tentacle")
    tentacle.flip=false
    tentacle.pos={x=tower.pos.x-tentacle.search_off_x,y=tower.pos.y}
    scripts[tentacle]=coroutine.create(tentacle.main_script.update)
else
    block(tower,name)
end
advance(function() return store.paused end)
local state=board()
assert(state.last_auto_pause.reason=="tower_blocked")
assert(state.towers[1].block_info.clickable==false and state.towers[1].block_info.releasing==nil)
return _REAL_JSON.encode({start=start,stop=state})
"""


class NativeUnblockPhases(unittest.TestCase):
    def assert_handoff(self, rows):
        executor = Executor(TowerUnblock(type="tower_unblock"))
        executor.start(rows["start"], 30)
        self.assertIsNone(executor.next_step(rows["stop"], "tower_blocked"))
        self.assertEqual((executor.handoff, executor.executed, executor.resumes), ("not_clickable", [], 0))

    def test_veznan_timeout_keeps_proxy_and_uses_same_remove_animation(self):
        for phase in ("hold", "remove"):
            with self.subTest(phase=phase):
                self.assert_handoff(native("kr1", _NATIVE + f'local phase="{phase}"\n' + _TIMEOUT))

    def test_click_crossing_into_timed_hold_is_unsettled(self):
        rows = native("kr1", _NATIVE + _LATE_CLICK)
        executor = Executor(TowerUnblock(type="tower_unblock"))
        executor.start(rows["start"], 30)
        cmd, params = executor.next_step(rows["stop"], "tower_blocked")
        self.assertEqual((cmd, params), ("click_entity", rows["params"]))
        with self.assertRaises(BridgeCommandError) as error:
            executor.accept(cmd, rows["reply"])
        self.assertEqual(error.exception.code, "UNSETTLED")
        self.assertEqual((executor.executed, executor.resumes), ([], 0))

    def test_native_timed_blocks_and_jt_before_proxy_never_click_or_resume(self):
        for game, name in (("kr1", "mod_blackburn_tower"), ("kr1", "mod_jt_tower"),
                           ("kr2", "leviathan_tentacle"), ("kr3", "mod_mactans_tower_block")):
            with self.subTest(game=game, name=name):
                self.assert_handoff(native(game, _NATIVE + f'local name="{name}"\n' + _TIMED))

    def test_staggered_freeze_during_click_or_after_guarded_resume(self):
        # A second lock now vetoes the burst at the very tick it appears,
        # independently of the next frame's tracker poll.
        for offset, repoll in ((2, "false"), (2, "true"), (8, "true")):
            with self.subTest(offset=offset, repoll=repoll):
                rows = native("kr1", _NATIVE + f"local offset,repoll={offset},{repoll}\n" + _STAGGERED)
                executor = Executor(TowerUnblock(type="tower_unblock"))
                executor.start(rows["start"], 30)
                cmd, params = executor.next_step(rows["stop"], "tower_blocked")
                self.assertEqual((cmd, params), ("click_entity", rows["params"]))
                if offset == 2:
                    reply = rows["reply"]
                    self.assertEqual((reply["pulse_ticks"], reply["clicks_applied"]), (2, 1))
                    self.assertTrue(reply["early_stopped"] and reply["still_clickable"])
                    self.assertEqual(reply["receipt"]["other_pause_reasons"], ["tower_blocked"])
                    self.assertGreater(rows["after"]["event_seq"], rows["stop"]["event_seq"])
                    with self.assertRaises(BridgeCommandError) as error:
                        executor.accept(cmd, reply)
                    self.assertEqual(error.exception.code, "UNSETTLED")
                    self.assertEqual((executor.executed, executor.resumes), ([], 0))
                    self.assertTrue(rows["after"]["paused"])
                else:
                    executor.accept(cmd, rows["reply"])
                    step = executor.next_step(rows["after"], "tower_blocked")
                    self.assertEqual(step[0], "set_paused")
                    executor.accept(step[0], rows["resumed"])
                    cmd, params = executor.next_step(rows["next"], "tower_blocked")
                    self.assertEqual((cmd, params["entity_id"]), ("click_entity", rows["second"]))

    def test_native_single_and_multi_tower_release_resume_and_new_blocker(self):
        for name, count, pulses in (("mod_veznan_tower", 1, 5), ("mod_veznan_tower", 8, 5),
                                    ("mod_jt_tower", 1, 6), ("mod_jt_tower", 4, 6)):
            with self.subTest(name=name, count=count):
                rows = native("kr1", _NATIVE + f'local name,count="{name}",{count}\n' + _UNBLOCK)
                executor = Executor(TowerUnblock(type="tower_unblock"))
                executor.start(rows["start"], 30)
                for stop in rows["stops"]:
                    state = stop["stop"]
                    for row in stop["clicks"]:
                        cmd, params = executor.next_step(state, "tower_blocked")
                        self.assertEqual((cmd, params), ("click_entity", row["params"]))
                        reply, state = row["reply"], row["after"]
                        self.assertEqual((reply["pulse_ticks"], reply["clicks_applied"]), (pulses, 3))
                        executor.accept(cmd, reply)
                        tower = next(t for t in state["towers"] if t["id"] == reply["target_tower_id"])
                        self.assertTrue(tower["block_info"]["releasing"])
                        self.assertFalse(tower["block_info"]["clickable"])
                        self.assertEqual(tower["block_info"]["blocker_id"], params["entity_id"])
                    cmd, params = executor.next_step(state, "tower_blocked")
                    self.assertEqual(cmd, "set_paused")
                    expected = stop["resume_params"]
                    self.assertAlmostEqual(params["pause_guard"].pop("max_run_seconds"),
                                           expected["pause_guard"].pop("max_run_seconds"))
                    self.assertEqual(params, expected)
                    self.assertEqual(stop["resumed"]["receipt"]["tick"], reply["receipt"]["tick"])
                    executor.accept(cmd, stop["resumed"])
                self.assertEqual(executor.resumes, 2)
                self.assertEqual(len(executor.executed), count + 1)
                self.assertEqual(len({r["blocker_id"] for r in executor.executed}), count + 1)
                self.assertTrue(all(r["status"] == "releasing" for r in executor.executed))
                if count > 1:
                    last = rows["stops"][0]["clicks"][-1]["after"]
                    self.assertTrue(any(t["blocked"] is False for t in last["towers"]))
                    self.assertTrue(any(t["blocked"] is True for t in last["towers"]))
