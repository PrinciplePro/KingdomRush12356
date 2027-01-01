"""Offline pause tests on native paths. No game process or save data."""

import tempfile
import unittest
from unittest.mock import Mock

from mcp_bridge.session import TacticalSession
from tactics.bridge_client import BridgeCommandError
from tests.support.bridge import make_initial_state
from tests.support.luajit import GAMES, native

_STEP = """
level_paths(3)
local function at(e,n,pi)
    pi=pi or 1
    e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=pi,1,P:get_end_node(pi)-n
    e.pos=P.paths[pi][1][e.nav_path.ni]
    return e
end
local function step(opts)
    local cfg={enabled=true,wave_start=false,new_enemy_type=false,clear_last=true}
    for k,v in pairs(opts or {}) do cfg[k]=v end
    call("configure_auto_pause",cfg)
    call("set_paused",{paused=false})
    tick()
    bridge:update(1/30)
    assert(not bridge.last_error,bridge.last_error)
    local stop=bridge.tracker.last_auto_pause
    return stop and stop.detail
end
"""


class LeakAlerts(unittest.TestCase):
    def test_execute_defaults_explicit_opt_out_and_reset(self):
        with tempfile.TemporaryDirectory() as root:
            session = TacticalSession(data_dir=root, poll_interval=0)
            client = session._client = Mock()
            client.get_state.return_value = make_initial_state()
            client.get_events.return_value = {"events": [], "last_seq": 0}
            client.configure_auto_pause.return_value = {}
            for opts, pair in [({}, (5, 2)), (dict(leak_critical_eta=0), (0, 0)),
                               (dict(leak_danger_eta=6, leak_critical_eta=0), (6, 0)),
                               (dict(leak_critical_eta=3), (5, 3)), (dict(pause_on=[]), (5, 2))]:
                session.execute(**opts)
                cfg = client.configure_auto_pause.call_args.kwargs
                self.assertEqual((cfg["leak_danger_eta"], cfg["leak_critical_eta"]), pair)
                self.assertEqual(cfg["leak_danger"], "pause_on" not in opts)
            with self.assertRaises(BridgeCommandError):
                session.execute(leak_danger_eta=-1)

    def test_new_battle_resets_before_first_command(self):
        for gid in GAMES:
            with self.subTest(gid=gid):
                native(gid, """
local function config(p) return call("configure_auto_pause",p).auto_pause_config end
local first=config({leak_danger_nodes=12,leak_critical_nodes=5,leak_danger_eta=6,leak_critical_eta=1})
assert(first.leak_danger_nodes==12 and first.leak_danger_eta==6)
assert(config({clear_last=true}).leak_critical_nodes==5)
store.restart_count=1
local retry=call("get_state").auto_pause_config
assert(retry.leak_danger_nodes==30 and retry.leak_critical_nodes==10)
assert(retry.leak_danger_eta==5 and retry.leak_critical_eta==2)
config({leak_critical_eta=0,leak_critical_nodes=1})
store.level_idx=2
local next_level=config({leak_danger_nodes=36})
assert(next_level.leak_danger_nodes==36 and next_level.leak_critical_nodes==10)
assert(next_level.leak_danger_eta==5 and next_level.leak_critical_eta==2)
assert(send("configure_auto_pause",{leak_danger_eta=-1}).error.code=="INVALID_PARAMS")
return "true"
""")

    def test_default_eta_and_shrinking_other_lane(self):
        native("kr1", _STEP + """
local air=at(spawn("enemy_gargoyle"),24,2)
assert(step().flying)
local wolf=at(spawn("enemy_wolf_small"),46)
local w=step({leak_danger_nodes=12})
assert(w.enemy_id==wolf.id and w.tier=="warning" and w.eta_sec>4 and w.eta_sec<=5)
assert(call("get_state").enemies[2].eta_sec==w.eta_sec)
at(wolf,40)
assert(not step({leak_danger_nodes=5}))
at(wolf,18)
local c=step({leak_danger_nodes=1})
assert(c.enemy_id==wolf.id and c.tier=="critical" and c.eta_sec<=2)
assert(not step({leak_danger_nodes=30}))
return "true"
""")

    def test_edits_do_not_rearm_a_stationary_or_advancing_actor(self):
        native("kr1", _STEP + """
local w=at(spawn("enemy_wolf_small"),30)
assert(step({leak_critical_eta=0}).tier=="warning")
assert(not step({leak_danger_nodes=12}))
at(w,12)
assert(not step())
assert(not step({leak_danger_nodes=30}))
assert(step({leak_critical_eta=2}).tier=="critical")
assert(not step({leak_critical_eta=0,leak_critical_nodes=1}))
assert(not step({leak_critical_eta=2,leak_critical_nodes=10}))
at(w,43)
assert(not step())
at(w,28)
assert(step().tier=="warning")
return "true"
""")

    def test_faster_or_airborne_overtake_but_not_an_entire_pack(self):
        native("kr1", _STEP + """
local slow=at(spawn("enemy_ogre"),22)
assert(step().enemy_id==slow.id)
local w=at(spawn("enemy_wolf_small"),40)
assert(step().enemy_id==w.id)
for i=1,12 do at(spawn("enemy_wolf_small"),42) end
assert(not step())
local air=at(spawn("enemy_gargoyle"),27)
assert(step().enemy_id==air.id)
assert(not step())
at(w,18)
assert(step().tier=="critical")
assert(not step())
at(air,10)
assert(step().enemy_id==air.id)
assert(not step())
return "true"
""")

    def test_boost_in_merged_pack_does_not_ping_pong_when_speed_returns(self):
        native("kr1", _STEP + """
local first=at(spawn("enemy_wolf_small"),32)
local other=at(spawn("enemy_wolf_small"),46)
local speed=other.motion.max_speed
assert(step().enemy_id==first.id)
assert(not step())
other.motion.max_speed=speed*1.9
local next_hit=step()
assert(next_hit.enemy_id==other.id and next_hit.tier=="warning")
other.motion.max_speed=speed
assert(not step())
at(first,17)
assert(step().tier=="critical")
return "true"
""")

    def test_stun_release_merges_peers_without_consuming_flight_or_another_path(self):
        native("kr1", _STEP + """
local su=require("script_utils")
local pack={}
for i=1,12 do pack[i]=at(spawn("enemy_wolf_small"),29) end
assert(step().tier=="warning")
for _,e in ipairs(pack) do su.stun_inc(e) end
assert(not step())
for _,e in ipairs(pack) do su.stun_dec(e) end
local air=at(spawn("enemy_gargoyle"),25)
local other=at(spawn("enemy_wolf_small"),32,2)
local seen={}
for i=1,3 do
    local hit=assert(step())
    seen[hit.enemy_id]=true
end
assert(seen[pack[1].id] and seen[air.id] and seen[other.id])
assert(not step())
return "true"
""")
