"""Batch 3B offline checks against Steam LuaJIT, menus, entities, levels and paths."""

import unittest
from unittest.mock import Mock

from mcp_bridge.server import _ok_result
from mcp_bridge.session import TacticalSession
from tactics.advisor import summarize_state
from tactics.bridge_client import BridgeCommandError
from tactics.topology import analyze_tower_topology
from tests.test_batch2 import _run_native
from tests.test_batch3a import _BATTLE


GAMES = ("kr1", "kr2", "kr3")
_PATHS = """
KR_PATH_GAME = KR_GAME
local function load_entry(name)
    local key = name:gsub("^"..KR_GAME.."/",""):gsub("%.lua$",""):gsub("/",".")
    return (assert(package.preload[key], name))
end
love.filesystem.load = load_entry
love.filesystem.isFile = function(name) return load_entry(name) ~= nil end
local G = require("grid_db")
local function level_paths(idx)
    local name = string.format("level%02d",idx)
    assert(G:load(name))
    P:load(name,{left=0, right=REF_W, top=REF_H, bottom=0})
    assert(#P.paths>0)
    store.level_idx = idx
end
"""

_L02 = """
level_paths(2)
local level = require("data.levels.level02_" .. (KR_GAME=="kr2" and "loc" or "data"))
for _,v in ipairs(level.entities_list or level.holders) do
    if level.holders or (v.template:find("^tower_") and
            (v["editor.game_mode"]==0 or v["editor.game_mode"]==GAME_MODE_CAMPAIGN)) then
        local name = v.template or (v.type=="legionarcher" and "tower_archer_hammerhold" or "tower_holder")
        local e = spawn(name)
        e.pos = v.pos
        e.tower.holder_id = v["tower.holder_id"] or v.id
        e.tower.default_rally_pos = v["tower.default_rally_pos"] or v.rally_pos
        if e.barrack then e.barrack.rally_pos = e.tower.default_rally_pos end
    end
end
local state = call("get_state")
return _REAL_JSON.encode({state=state,events=call("get_events")})
"""


_STEP = """
call("get_state")
local function advance(opts)
    local cfg = {enabled=true, wave_start=false, new_enemy_type=false, hero_ready=false, clear_last=true}
    for k,v in pairs(opts or {}) do cfg[k]=v end
    call("configure_auto_pause",cfg)
    call("set_paused",{paused=false})
    tick()
    bridge:update(1/30)
    assert(not bridge.last_error,bridge.last_error)
    return store.paused and bridge.tracker.last_auto_pause
end
"""


def native(gid, script):
    return _run_native(gid, _BATTLE + _PATHS + script)


class Batch3B(unittest.TestCase):
    def test_observe_bytes_l02_campaign(self):
        # Fixed Batch 3A offline store, no overlay or saved notes, actual L02 campaign roster.
        for gid, before in zip(GAMES, (5312, 9624, 8025)):
            with self.subTest(gid=gid):
                data = native(gid, _L02)
                digest, _ = self.session_for(data).observe()
                after = len(_ok_result(digest).content[0].text.encode("utf-8"))
                self.assertEqual(after, before, (gid, before, after))
                self.assertFalse(any(t.get("special_holder") for t in digest["towers"]))

    def session_for(self, data):
        session = TacticalSession(data_dir="./tests/_no_notes", poll_interval=0.001)
        session._client = Mock()
        session._client.get_state.return_value = data["state"]
        session._client.get_events.side_effect = lambda since_seq, **kw: {
            **data["events"], "events": [e for e in data["events"]["events"] if e["seq"] > since_seq],
        }
        return session

    def test_native_menu_cards_all_branches_and_prices(self):
        for gid in GAMES:
            with self.subTest(gid=gid):
                data = native(gid, """
local holder = spawn("tower_holder")
holder.tower.holder_id = 1
local n = 1
for name,e in pairs(E.entities) do
    if e.tower and e.tower.level == 3 then
        n = n + 1
        spawn(name).tower.holder_id = n
    end
end
local cold = call("get_state", {tower_details=true})
for _,t in ipairs(call("get_state").towers) do
    assert(not t.card and not t.special_holder)
    for _,list in ipairs({t.build_options,t.upgrade_options}) do
        for _,opt in ipairs(list) do assert(not opt.card) end
    end
end
local filtered = call("get_state",{tower_details=true,holder_id="1"})
for _,t in ipairs(filtered.towers) do
    if t.holder_id ~= 1 and t.id ~= 1 then assert(not t.card and not t.upgrade_options[1].card) end
end
local branch = ({kr1="tower_ranger",kr2="tower_crossbow",kr3="tower_arcane"})[KR_GAME]
store.level.locked_towers = {branch}
i18n.current_locale="zh-Hans"
i18n.msgs["zh-Hans"]=require("strings_zh")
local count=0
for _,t in ipairs(call("get_state",{tower_details=true}).towers) do
    for _,opt in ipairs(t.upgrade_options) do
        assert(opt.card.template~=branch)
        count=count+1
        for _,p in pairs(opt.card.powers) do assert(#p.descriptions==#p.prices) end
    end
end
assert(count==7)
return _REAL_JSON.encode({state=cold,events=call("get_events")})
""")
                session = self.session_for(data)
                holder = session.inspect(target="tower", holder_id="T1")["tower"]
                session._client.get_state.assert_called_with(allow_wave_peek=False, tower_details=True, holder_id="1")
                base = {o["target_template"]: o["card"] for o in holder["build_options"]}
                self.assertEqual(len(base), 4)
                self.assertTrue(base["tower_barrack_1"]["auto_replenish"])
                self.assertEqual(base["tower_archer_1"]["attack"]["damage_type"], "physical")
                self.assertTrue(base["tower_archer_1"]["attack"]["can_hit_air"])
                self.assertEqual(base["tower_mage_1"]["attack"]["damage_type"], "magical")
                artillery = base["tower_rock_thrower_1" if gid == "kr3" else "tower_engineer_1"]["attack"]
                self.assertEqual((artillery["damage_type"], artillery["armor_factor"]), ("explosion", 0.5))
                self.assertFalse(artillery["can_hit_air"])
                branches = {}
                for t in data["state"]["towers"]:
                    if t["is_holder"]:
                        continue
                    self.assertIn("card", t)
                    self.assertEqual(len(t["upgrade_options"]), 2)
                    for opt in t["upgrade_options"]:
                        card = opt["card"]
                        branches[opt["target_template"]] = card["powers"]
                        for power in card["powers"].values():
                            self.assertTrue(power["stats"], card["template"])
                            self.assertIsInstance(power["first_full_cooldown"], bool)
                            self.assertEqual(len(power["descriptions"]), len(power["prices"]), card["template"])
                self.assertEqual(len(branches), 8)
                self.assertEqual(sum(map(len, branches.values())), 18)
                if gid == "kr1":
                    thorn = branches["tower_ranger"]["thorn"]
                    self.assertEqual(thorn["prices"], [300, 150, 150])
                    self.assertTrue(thorn["first_full_cooldown"])
                    stats = thorn["stats"]
                    self.assertAlmostEqual(stats["cooldown_sec"], 274 / 30)
                    self.assertTrue(stats["excludes_boss"])
                    self.assertFalse(stats["can_hit_air"])
                    self.assertEqual((stats["radius"], stats["max_targets"]), (200, [4, 6, 8]))
                    self.assertEqual(stats["modifier"]["duration_sec"], [1, 2, 3])
                    self.assertEqual(stats["modifier"]["damage_type"], "physical")
                    self.assertFalse(branches["tower_ranger"]["poison"]["first_full_cooldown"])
                    self.assertEqual(branches["tower_paladin"]["holystrike"]["stats"]["damage_type"], "physical")
                elif gid == "kr2":
                    self.assertEqual(branches["tower_mech"]["missile"]["stats"]["shots"], [2, 4])
                    drill = branches["tower_dwaarp"]["drill"]["stats"]
                    self.assertEqual((drill["damage_type"], drill["cooldown_sec"]), ("instakill", [26, 23, 20]))
                else:
                    burst = branches["tower_arcane"]["burst"]["stats"]
                    self.assertEqual((burst["damage_type"], burst["payload"]["damage_type"]), ("physical", "magical"))
                    self.assertEqual(burst["payload"]["damage_min"], [80, 160, 240])
                    sleep = branches["tower_arcane"]["slumber"]
                    self.assertTrue(sleep["first_full_cooldown"])
                    self.assertEqual(sleep["stats"]["cooldown_sec"], [20, 16, 12])
                    self.assertEqual(sleep["stats"]["modifier"]["duration_sec"], 4)

    def test_special_holders_hiring_and_paid_attacks(self):
        for gid in GAMES:
            with self.subTest(gid=gid):
                data = native(gid, """
local names = ({
    kr1={"tower_elf_holder","tower_sasquash_holder","tower_elf"},
    kr2={"tower_neptune_holder","tower_holder_blocked_jungle","tower_holder_blocked_underground",
         "tower_pirate_camp","tower_barrack_mercenaries"},
    kr3={"tower_ewok_holder","tower_holder_baby_ashbite","tower_bastion_holder","tower_black_baby_dragon"},
})[KR_GAME]
for i,name in ipairs(names) do spawn(name).tower.holder_id = i end
local cold = call("get_state",{tower_details=true})
local cards = {}
for _,t in ipairs(cold.towers) do
    local opt = t.build_options[1] or t.upgrade_options[1]
    cards[names[t.holder_id]] = t.special_holder and opt and opt.card or t.card
end
return _REAL_JSON.encode({state=call("get_state"),events=call("get_events"),cards=cards})
""")
                digest, _ = self.session_for(data).observe()
                self.assertEqual(sum(bool(t.get("special_holder")) for t in digest["towers"]), 2 if gid == "kr1" else 3)
                self.assertNotIn("card", str(digest["towers"]))
                cards = data["cards"]
                if gid != "kr2":
                    hut = cards["tower_elf_holder" if gid == "kr1" else "tower_ewok_holder"]
                    hire = hut["hires"][0]
                    self.assertEqual((hut["repair_cost"], hut["capacity"], hire["price"]), (100, 4, 100))
                    self.assertEqual(hire["total_at_capacity"], 500)
                    self.assertFalse(hut["auto_replenish"])
                if gid == "kr1":
                    self.assertEqual(cards["tower_sasquash_holder"]["activation"], "fireball")
                    self.assertEqual(hire["hp_max"], 100)
                    self.assertEqual((hire["melee"]["damage_min"], hire["ranged"]["damage_max"]), (25, 50))
                    self.assertEqual(hire["ranged"]["range"], 205)
                    self.assertFalse(cards["tower_elf"]["auto_replenish"])
                    self.assertEqual(cards["tower_elf"]["repair_cost"], 100)
                    self.assertEqual(cards["tower_elf"]["hires"][0]["total_at_capacity"], 500)
                    self.assertEqual(cards["tower_sasquash_holder"]["hires"][0]["total_at_capacity"], 400)
                elif gid == "kr2":
                    temple = cards["tower_neptune_holder"]
                    self.assertEqual((temple["template"], temple["repair_cost"]), ("tower_neptune", 500))
                    self.assertEqual(temple["powers"]["ray"]["stats"]["damage_type"], "true")
                    self.assertEqual(temple["powers"]["ray"]["prices"], [0, 500, 500])
                    self.assertEqual(cards["tower_holder_blocked_jungle"]["template"], "tower_holder")
                    self.assertEqual(cards["tower_holder_blocked_underground"]["repair_cost"], 200)
                    camp = cards["tower_barrack_mercenaries"]
                    self.assertFalse(camp["auto_replenish"])
                    self.assertEqual([h["total_at_capacity"] for h in camp["hires"]], [225, 450])
                    self.assertEqual([(p["price"], p["shots"]) for p in cards["tower_pirate_camp"]["paid_attacks"]],
                                     [(25, 1), (45, 2), (60, 3)])
                else:
                    dragon = cards["tower_holder_baby_ashbite"]
                    self.assertEqual((dragon["repair_cost"], dragon["unit"]["hp_max"]), (250, 450))
                    self.assertEqual(cards["tower_bastion_holder"]["repair_cost"], 250)
                    self.assertEqual(cards["tower_black_baby_dragon"]["paid_attacks"][0]["price"], 100)
                    self.assertEqual(cards["tower_bastion_holder"]["attack"]["payload"]["tick_sec"], 0.2)

    def test_enemies_only_this_run_even_outside_top_eight(self):
        for gid, bit in zip(GAMES, ("thorn", "twister", "raggify")):
            with self.subTest(gid=gid):
                data = native(gid, """
level_paths(2)
store.wave_group_number=4
local names = ({
    kr1={"enemy_wolf_small","enemy_gargoyle","enemy_demon","enemy_hobgoblin"},
    kr2={"enemy_desert_wolf_small","enemy_umbra_piece","enemy_wasp_queen","enemy_bloodshell"},
    kr3={"enemy_twilight_elf_harasser","enemy_twilight_scourger_banshee","enemy_boomshrooms","enemy_munchshrooms"}
})[KR_GAME]
local function add(name,ni)
    local e=spawn(name)
    e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=1,1,ni
    e.pos=P.paths[1][1][ni]
    if type(e.health.hp_max)=="table" then e.health.hp_max=e.health.hp_max[store.level_difficulty] end
    e.health.hp=e.health.hp_max
end
for _,name in ipairs(names) do add(name,10) end
for i=1,9 do add(names[3],40+i) end
store.paused=false
local st=call("get_state")
store.entities={}
store.paused=true
local empty=call("get_state")
return _REAL_JSON.encode({state=st,events=call("get_events"),empty=empty,names=names})
""")
                session = self.session_for(data)
                digest, _ = session.observe()
                dodge, immune, third, fourth = data["names"]
                self.assertEqual(len(digest["top_threats"]), 8)
                self.assertEqual({e["template"] for e in digest["top_threats"]}, {third})
                session._client.get_state.return_value = data["empty"]
                seen = session.inspect(target="enemies", allow_wave_peek=True)["enemies"]
                session._client.get_state.assert_called_with(allow_wave_peek=False)
                self.assertEqual(set(seen), set(data["names"]))
                self.assertEqual(seen[immune]["first_seen_wave"], 4)
                self.assertEqual(set(seen[immune]["immune_to"]) & {"thorn", "twister", "raggify"}, {bit})
                self.assertIn("unblockable", seen[immune]["immune_to"])
                self.assertEqual(seen[dodge]["dodge"]["scope"], "melee_only")
                if gid != "kr3":
                    self.assertEqual(seen[dodge]["dodge"]["chance"], 0.3)
                if gid == "kr1":
                    self.assertEqual(seen[dodge]["hp_max"], 35)
                    self.assertTrue(seen[immune]["flying"])
                    self.assertEqual(seen[third]["death_explosion"]["radius"], 60)
                    self.assertNotIn("death_spawn_count", seen[fourth])  # coin shower FX
                elif gid == "kr2":
                    self.assertEqual(seen[third]["death_spawn_count"], 5)
                    self.assertIn("drill", seen[fourth]["immune_to"])
                    self.assertEqual(seen[fourth]["armor"], 0.95)
                else:
                    self.assertEqual(seen[immune]["lives_cost"], 0)
                    self.assertEqual(seen[dodge]["dodge"]["cooldown_sec"], 7)
                    self.assertEqual(seen[third]["death_explosion"]["damage_min"], 40)
                    self.assertEqual(seen[fourth]["death_spawn_count"], 2)
                data["empty"]["event_epoch"] += 1
                data["events"]["event_epoch"] = data["empty"]["event_epoch"]
                self.assertEqual(session.inspect(target="enemies")["enemies"], {})
                with self.assertRaises(BridgeCommandError):
                    session.inspect(target="waves")

                session = self.session_for(data)
                data["state"]["event_epoch"] = data["empty"]["event_epoch"]
                session._client.configure_auto_pause.return_value = {}
                session._client.get_state.side_effect = [data["empty"], data["state"], data["empty"], data["empty"]]
                session.execute()
                self.assertEqual(session.inspect(target="enemies")["enemies"], seen)

    def test_lane_tiers_pack_control_escape_and_clear(self):
        result = native("kr1", "level_paths(3)\n" + _STEP + """
local U, SU = require("utils"), require("script_utils")
local function place(e,pi,n)
    e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=pi,1,P:get_end_node(pi)-n
    e.pos=P.paths[pi][1][e.nav_path.ni]
    assert(P:nodes_to_goal(e.nav_path)==n)
end
local function wolf(pi,n)
    local e=spawn("enemy_wolf_small")
    place(e,pi,n)
    return e
end
local function expect(pi,tier)
    local r=advance()
    if pi then
        assert(r and r.reason=="leak_danger" and r.detail.path_index==pi and r.detail.tier==tier,
            "expected "..pi.." "..tier.." got ".._REAL_JSON.encode(r))
    else assert(not r, _REAL_JSON.encode(r)) end
end
local first=wolf(1,29)
expect(1,"warning")
for i=2,28 do wolf(1,30); expect() end
place(first,1,10)
expect(1,"critical")
expect()
local other=wolf(2,20)
expect(2,"warning")
place(first,1,14)
expect()
place(first,1,9)
expect()  -- still in the five-node critical margin
place(first,1,16)
expect()
place(first,1,9)
expect(1,"critical")
SU.stun_inc(first)
expect()
SU.stun_dec(first)
expect(1,"critical")
local blocker=spawn(E.entities.tower_barrack_1.barrack.soldier_type)
local escaping=wolf(1,22)
U.block_enemy(store,blocker,escaping)
expect()
U.unblock_target(store,blocker)
expect(1,"warning")  -- still other uncontrolled wolves on path 1
expect()
place(escaping,1,39)
expect()
place(escaping,1,25)
expect(1,"warning")
SU.stun_inc(other)
expect()
assert(not bridge.tracker.leak_alert_tier[2])
SU.stun_dec(other)
expect(2,"warning")
store.entities={}
expect()
assert(not next(bridge.tracker.leak_alert_tier))
store.wave_group_number=store.wave_group_number+1
local w=wolf(1,28)
SU.stun_inc(w)
expect()
SU.stun_dec(w)
expect(1,"warning")
w.health.dead=true
bridge:update(1/30)
assert(not bridge.tracker.leak_alert_tier[1])
wolf(1,28)
expect(1,"warning")
return _REAL_JSON.encode(bridge.tracker.last_auto_pause)
""")
        self.assertEqual(result["detail"]["nodes_to_goal"], 28)

    def test_native_path_connections_and_long_eta_do_not_rearm(self):
        for gid, nodes in zip(GAMES, (165, 125, 135)):
            with self.subTest(gid=gid):
                hit = native(gid, """
level_paths(({kr1=7,kr2=12,kr3=13})[KR_GAME])
local pi=KR_GAME=="kr1" and 2 or 1
local e=spawn(({kr1="enemy_wolf_small",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME])
e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=pi,1,P:get_end_node(pi)-2
e.pos=P.paths[pi][1][e.nav_path.ni]
""" + _STEP + """
assert(not advance({leak_critical_eta=1}))
local hit=advance({leak_critical_eta=1000})
assert(hit and hit.reason=="leak_danger" and hit.detail.tier=="critical")
assert(hit.detail.nodes_to_goal==P:nodes_to_goal(e.nav_path))
assert(not advance({leak_critical_eta=1000}))
local dist=0
local ni=e.nav_path.ni
while pi do
    local path=P.paths[pi][1]
    for i=ni,P:get_end_node(pi)-1 do
        local a,b=path[i],path[i+1]
        dist=dist+math.sqrt((a.x-b.x)^2+(a.y-b.y)^2)
    end
    pi,ni=P.path_connections[pi],1
end
assert(math.abs(hit.detail.eta_sec-dist/e.motion.max_speed)<0.006)
return _REAL_JSON.encode(hit.detail)
""")
                self.assertEqual(hit["nodes_to_goal"], nodes)
                self.assertGreater(hit["eta_sec"], 1)

    def test_same_thresholds_rearm_only_on_change_or_recovery(self):
        result = native("kr1", """
local h=spawn("hero_gerald")
h.hero.level,h.hero.xp=1,0
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
""" + _STEP + """
local cfg={gold_threshold=250,hero_low_hp=0.35}
assert(advance(cfg).reason=="gold_threshold")
assert(not advance(cfg))
cfg.gold_threshold=300
assert(advance(cfg).reason=="gold_threshold")
store.player_gold=299
assert(not advance(cfg))
store.player_gold=300
assert(advance(cfg).reason=="gold_threshold")
local function hp(r)
    h.health.hp=h.health.hp_max*r
    return advance(cfg)
end
assert(hp(0.25).reason=="hero_low_hp")
assert(not hp(0.25))
assert(not hp(0.39))
assert(not hp(0.25))
assert(not hp(0.55))
assert(hp(0.25).reason=="hero_low_hp")
cfg.hero_low_hp=0.3
assert(hp(0.25).reason=="hero_low_hp")
assert(not hp(0.25))
return _REAL_JSON.encode({ok=true})
""")
        self.assertTrue(result["ok"])

    def test_fire_at_rally_coordinates_and_uncovered_exit(self):
        for gid, slot, output in zip(GAMES, ("2", "02", "20"), ("1", "01", "28")):
            with self.subTest(gid=gid):
                # Build on the actual L02 pads. KR2 also starts with two legion archer towers.
                layout = _L02.replace("local e = spawn(name)", """
        local i = tonumber(v["tower.holder_id"] or v.id)
        local a,b = 2,1
        if KR_GAME=="kr3" then a,b=20,28 end
        local e = spawn(i==a and "tower_barrack_1" or i==b and "tower_archer_1" or name)
""")
                st = native(gid, layout)["state"]
                towers = st["towers"]
                topo = analyze_tower_topology(towers, st["paths"])
                points = topo["towers"][slot]["rally_candidates"]
                for p in points:
                    expected = []
                    for t in towers:
                        if not t.get("attack_range"):
                            continue
                        dx = p["x"] - t["pos"]["x"] - t["range_offset"]["x"]
                        dy = p["y"] - t["pos"]["y"] - t["range_offset"]["y"]
                        if dx**2 + (dy / 0.7)**2 <= t["attack_range"]**2:
                            expected.append("T" + t["holder_id"])
                    self.assertEqual(p["covered_by"], expected)
                self.assertEqual(points[0]["covered_by"], ["T" + output])
                self.assertTrue(points[1]["exit_fallback"])
                self.assertEqual(points[1]["covered_by"], [])
                self.assertLess(points[1]["dist_to_exit"], points[0]["dist_to_exit"])
                hot = next(t for t in summarize_state(st)["towers"] if t["holder_id"] == slot)
                self.assertEqual(hot["rally_candidates"], points[:2])
                for flag in ("blocked", "constructing", "is_holder"):
                    unavailable = [{**t, flag: True} if t["holder_id"] == output else t for t in towers]
                    topo = analyze_tower_topology(unavailable, st["paths"])
                    for p in topo["towers"][slot]["rally_candidates"]:
                        self.assertNotIn("T" + output, p["covered_by"])

    def test_durax_clone_offset_native_invalid_range_shortens_to_anchor(self):
        result = native("kr3", """
level_paths(2)
local path=P.paths[1][1]
local index=math.floor(#path/2)
local t=spawn("tower_barrack_1")
t.tower.holder_id=27
t.barrack.rally_pos=path[index]
local main=spawn("hero_durax")
local clone=spawn("hero_durax_clone")
for _,h in ipairs({main,clone}) do h.pos=path[index+10];h.nav_rally.pos=h.pos end
local function move(offset,pi)
    local r=call("move_hero",{near_tower="T27",hero_id=clone.id,offset=offset,path_index=pi})
    assert(r.hero_id==clone.id and not main.nav_rally.new)
    for i,p in ipairs(path) do
        if r.rally_pos.x==p.x and r.rally_pos.y==p.y then return i,r.offset end
    end
    error("not on path")
end
assert(move()==index and move("center")==index)
local front=move("front",1)
local back=move("back")
assert(front<index-1 and back>index+1)
P:add_invalid_range(1,front,front,NF_RALLY)
assert(move("front",1)==front+1)
P:add_invalid_range(1,front,index-1,NF_RALLY)
local fallback,offset=move("front",1)
assert(fallback==index and offset=="center")
P:add_invalid_range(1,index+1,back,NF_RALLY)
assert(move("back",1)==index)
assert(send("move_hero",{near_tower="T27",offset="front",path_index=99}).error.code=="INVALID_TARGET")
assert(send("move_hero",{near_tower="T27",offset="left"}).error.code=="INVALID_PARAMS")
assert(send("move_hero",{x=path[index].x,y=path[index].y,offset="back"}).error.code=="INVALID_PARAMS")
return _REAL_JSON.encode(call("move_hero",{near_tower="T27",hero_id=main.id,offset="center"}))
""")
        self.assertEqual(result["template_name"], "hero_durax")
        self.assertEqual(result["anchor_source"], "barrack_rally")

    def test_xp_gap_only_for_live_levelable_heroes_during_combat(self):
        state = native("kr1", """
level_paths(2)
local h=spawn("hero_gerald")
h.hero.level,h.hero.xp=1,0
h.hero.fn_level_up(h,store)
h.health.hp=h.health.hp_max
h.pos=P.paths[1][1][90]
local function gap(sec)
    store.tick_ts=store.tick_ts+sec
    return call("get_state").heroes[1].xp_stalled_sec
end
assert(not gap(40))
local e=spawn("enemy_wolf_small")
e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=1,1,30
e.pos=P.paths[1][1][30]
assert(not gap(0) and not gap(11))
assert(gap(1)==12 and gap(0)==12)
local stalled=call("get_state")
h.hero.xp=h.hero.xp+1
assert(not gap(1))
gui.manual_gui_hide=true
assert(not gap(20))
gui.manual_gui_hide=false
assert(not gap(20) and gap(13)==13)
h.health.dead=true
assert(not gap(20))
h.health.dead=false
assert(not gap(20) and gap(13)==13)
e.health.dead=true
assert(not gap(20))
e.health.dead=false
assert(not gap(20) and gap(14)==14)
h.hero.level=10
assert(not gap(20) and not gap(20))
return _REAL_JSON.encode(stalled)
""")
        self.assertEqual(summarize_state(state)["heroes"][0]["xp_stalled_sec"], 12)

    def test_deployed_mech_and_bastion_have_separate_fire_origins(self):
        data = native("kr2", """
level_paths(2)
local t=spawn("tower_mech")
t.pos=P.paths[1][1][80]
local mech=spawn(t.barrack.soldier_type)
t.barrack.soldiers[1]=mech
mech.pos=P.paths[1][1][105]
local live=call("get_state").towers[1]
assert(live.fire_origin.x==mech.pos.x and live.fire_origin.y==mech.pos.y)
store.entities[mech.id]=nil
assert(not call("get_state").towers[1].fire_origin)
return _REAL_JSON.encode(live.fire_origin)
""")
        self.assertEqual(data["range"], 128)
        data = native("kr3", """
level_paths(2)
local t=spawn("tower_bastion")
t.tower.default_rally_pos=P.paths[1][1][80]
local t1=call("get_state").towers[1]
assert(t1.fire_origin.x==t.tower.default_rally_pos.x and t1.fire_origin.y==t.tower.default_rally_pos.y)
return _REAL_JSON.encode(t1.fire_origin)
""")
        self.assertEqual(data["range"], 150)

    def test_kr1_l07_uses_actual_tunnel_transit_time(self):
        detail = native("kr1", """
level_paths(7)
local tunnel
for _,v in ipairs(require("data.levels.level07_data").entities_list) do
    if v.template=="tunnel" and v["tunnel.pick_pi"]==2 then
        local t=spawn(v.template)
        tunnel=t.tunnel
        tunnel.pick_pi,tunnel.place_pi=v["tunnel.pick_pi"],v["tunnel.place_pi"]
        local ok,err=coroutine.resume(coroutine.create(t.main_script.update),t,store)
        assert(ok,err)
    end
end
local e=spawn("enemy_wolf_small")
e.nav_path.pi,e.nav_path.spi,e.nav_path.ni=tunnel.pick_pi,1,tunnel.pick_ni
e.pos=P.paths[tunnel.pick_pi][1][tunnel.pick_ni]
""" + _STEP + """
local hit=advance({leak_critical_eta=1000})
local tail=P.paths[tunnel.place_pi][1]
local dist=tunnel.length/tunnel.speed_factor
for i=tunnel.place_ni,P:get_end_node(tunnel.place_pi)-1 do
    dist=dist+math.sqrt((tail[i].x-tail[i+1].x)^2+(tail[i].y-tail[i+1].y)^2)
end
assert(math.abs(hit.detail.eta_sec-dist/e.motion.max_speed)<0.006)
return _REAL_JSON.encode(hit.detail)
""")
        self.assertEqual(detail["nodes_to_goal"], 164)

    def test_first_purchase_matches_native_tower_coroutines(self):
        for gid in GAMES:
            with self.subTest(gid=gid):
                data = native(gid, """
local name=({kr1="tower_arcane_wizard",kr2="tower_dwaarp",kr3="tower_arcane"})[KR_GAME]
local t=spawn(name)
local co=coroutine.create(t.main_script.update)
local function step()
    local ok,err=coroutine.resume(co,t,store)
    assert(ok,err)
end
step()
local before=call("get_state",{tower_details=true}).towers[1].card
tick()
for _,p in pairs(t.powers) do p.level,p.changed=1,true end
step()
for i=2,3 do assert(t.attacks.list[i].ts==store.tick_ts) end
local after=call("get_state",{tower_details=true}).towers[1].card
for key,p in pairs(before.powers) do
    assert(p.first_full_cooldown and p.level==0 and after.powers[key].level==1)
    assert(after.powers[key].first_full_cooldown)
end
local a=t.attacks.list[3]
return _REAL_JSON.encode({card=after,cd=a.cooldown+(a.cooldown_inc or 0)})
""")
                power = {"kr1": "teleport", "kr2": "drill", "kr3": "slumber"}[gid]
                cooldown = data["card"]["powers"][power]["stats"]["cooldown_sec"]
                self.assertEqual(cooldown[0] if isinstance(cooldown, list) else cooldown, data["cd"])
