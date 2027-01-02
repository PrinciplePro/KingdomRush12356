"""Manual KR3 hero spells, from live templates through the desktop button."""

import unittest

from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import BridgeCommandError
from tests.support.kr3_ultimate import ultimate
from tests.support.luajit import native
from tests.support.orders import battle
from tests.support.reinforcements import spec


AIR = {
    "elves_archer": True, "elves_denas": False, "arivan": True, "regson": True,
    "faustus": None, "bravebark": False, "xin": False, "catha": True,
    "rag": False, "veznan": True, "durax": False, "lilith": None,
    "bruce": False, "lynn": True, "phoenix": None, "wilbur": True,
}


_MATRIX = """
local function read()
    local st=call("get_state")
    for _,s in ipairs(st.heroes[1].skills) do
        if s.name=="ultimate" then return st.abilities[1],s end
    end
    error("missing ultimate skill")
end
local expected=sk.cooldown and sk.cooldown[rank] or ut.cooldown
assert(expected>0 and ut.cooldown==expected)
local before,skill=read()
local initial=btn.cooldown_time
local function rejected(p)
    local r=send("cast_ability",p)
    assert(not r.ok and not cast and btn.mode=="default")
    return r.error.code
end
assert(rejected({slot=3})=="INVALID_PARAMS")
h.health.dead=true
assert(rejected(params)=="HERO_DEAD")
h.health.dead=false
gui.heroes={}
GG.heroes=gui.heroes
assert(rejected(params)=="HERO_ABSENT")
gui.heroes={{hero_id=h.id}}
GG.heroes=gui.heroes
local bad={slot=3,x=-900,y=-900}
local rejection
if not ut:can_fire_fn(bad.x,bad.y,store) then rejection=rejected(bad) end
enemy("enemy_gnoll_reaver",70)
assert(ut:can_fire_fn(params.x,params.y,store))
local data=call("cast_ability",params)
assert(data.slot==3 and data.ability_id=="power_3" and store.paused and data.receipt.tick==store.tick)
assert(cast.template_name==controller and cast.level==rank and cast.owner==h)
assert(cast.pos.x==params.x and cast.pos.y==params.y)
assert(btn.mode=="cooldown" and btn.cooldown_view.start_ts==store.ts and btn.cooldown_time==expected)
local r=send("cast_ability",params)
assert(not r.ok and r.error.code=="ABILITY_COOLDOWN")
-- Deliberately disagree with the button. Only store.ts advances.
ut.cooldown=expected+11
store.ts=store.ts+0.75
local active,active_skill=read()
for _,v in ipairs({active,active_skill}) do
    assert(v.cooldown_total==expected and v.cooldown_remaining==expected-0.75)
end
return _REAL_JSON.encode({before=before,skill=skill,initial=initial,expected=expected,
    rejection=rejection,after=data.ability})
"""


class TestHeroSpells(unittest.TestCase):
    def test_all_controllers_at_base_and_max_rank(self):
        for hero, air in AIR.items():
            for rank in (0, 3):
                with self.subTest(hero=hero, rank=rank):
                    row = native("kr3", ultimate(hero, rank) + _MATRIX)
                    before, after = row["before"], row["after"]
                    self.assertEqual(row["initial"], 2)  # native PowerButton.initialize, GUI L1859
                    self.assertEqual(before["controller_name"], f"hero_{hero}_ultimate")
                    self.assertTrue(before["usable"])
                    self.assertEqual(before["cooldown_remaining"], 0)
                    self.assertEqual(after["unusable_reason"], "ABILITY_COOLDOWN")
                    self.assertEqual(after["cooldown_remaining"], row["expected"])
                    for v in (before, after):
                        self.assertEqual(v["target_mode"], "point")
                        self.assertIs(v.get("can_hit_air"), air)
                    for v in (before, row["skill"], after):
                        self.assertEqual(v["cooldown_total"], row["expected"])
                    if hero == "wilbur":
                        self.assertNotIn("rejection", row)
                    else:
                        enemy = hero in ("regson", "lynn", "durax")
                        self.assertEqual(row["rejection"], "NO_VALID_ENEMY" if enemy else "INVALID_TERRAIN")

    def test_first_cast_requires_a_real_controller_cooldown_and_placeholder(self):
        for rank in range(4):
            with self.subTest(rank=rank):
                data = native("kr3", ultimate("regson", rank) + """
local function total() return call("get_state").abilities[1].cooldown_total end
local expected=assert(sk.cooldown[rank])
local ready=total()
assert(btn.cooldown_time==2)
btn.cooldown_view.start_ts=store.ts
local already_cast=total()
btn.cooldown_view.start_ts=nil
btn.cooldown_time=expected+1
local populated=total()
btn.cooldown_time=2
ut.cooldown=nil
local missing=total()
return _REAL_JSON.encode({ready,already_cast,populated,missing,expected})
""")
                self.assertEqual(data[:4], [data[4], 2, data[4] + 1, 2])

    def test_hero_in_store_without_gui_binding_cannot_consume_button(self):
        result = native("kr3", ultimate("wilbur") + """
gui.heroes,GG.heroes=nil,nil
local ability=call("get_state").abilities[1]
local r=send("cast_ability",params)
return _REAL_JSON.encode({ability.unusable_reason or "ready",r.error and r.error.code or "ok",btn.mode})
""")
        self.assertEqual(result, ["HERO_ABSENT", "HERO_ABSENT", "default"])

    def test_manual_cast_never_uses_a_guard_or_another_slot(self):
        with battle(ultimate("wilbur"), "kr3") as w:
            cmd = dict(cmd="cast_ability", ability_id="power_3", x=821, y=469)
            result = w.session.act([cmd])
            self.assertTrue(result["ok"])
            ability = result["results"][0]["data"]["ability"]
            self.assertEqual((ability["slot"], ability["unusable_reason"]), (3, "ABILITY_COOLDOWN"))
            self.assertEqual(w.sent("cast_ability"), [dict(ability_id="power_3", x=821, y=469)])
        for slot in (1, "3"):
            with self.subTest(slot=slot):
                r = native("kr3", ultimate("wilbur") + f"require('storage').active_slot_idx={slot!r}\n" + """
local reply=send("cast_ability",params)
assert(not reply.ok and not cast)
return _REAL_JSON.encode(btn.mode)
""")
                self.assertEqual(r, "default")

    def test_unverifiable_or_broken_native_validator_never_fires(self):
        for fault, code in (
            ("ut.can_fire_fn=nil", "ABILITY_UNAVAILABLE"),
            ("ut.can_fire_fn=true", "ABILITY_UNAVAILABLE"),
            ("function E:get_template() return nil end", "ABILITY_UNAVAILABLE"),
            ('function E:get_template() error("lookup failed") end', "INTERNAL_ERROR"),
            ('function ut:can_fire_fn() error("bad predicate") end', "INTERNAL_ERROR"),
            ("function ut:can_fire_fn() return false end", "INVALID_TARGET"),
        ):
            with self.subTest(fault=fault):
                reply = native("kr3", ultimate("wilbur") + fault + """
local r=send("cast_ability",params)
return _REAL_JSON.encode({reply=r,mode=btn.mode,fired=cast~=nil})
""")
                self.assertFalse(reply["fired"])
                self.assertEqual(reply["mode"], "default")
                self.assertEqual(reply["reply"]["error"]["code"], code)

    def test_manual_failure_detail_stops_batch_and_keeps_blackbox_code(self):
        with battle(ultimate("lynn"), "kr3") as w:
            order = dict(cmd="cast_ability", ability_id="power_3", x=821, y=469)
            with self.assertRaises(BridgeCommandError):
                w.session.execute(standing_orders=[spec("kr3", ability_id="power_3", slot=3)])
            self.assertFalse(w.calls)
            result = w.session.act([order, order])
            self.assertEqual((result["executed_count"], result["failed_step"]), (0, 0))
            self.assertEqual(result["error"]["code"], "NO_VALID_ENEMY")
            self.assertEqual(result["error"]["detail"]["reason"], "no_valid_enemy")
            self.assertEqual(w.actions[0]["error_code"], "NO_VALID_ENEMY")
            self.assertEqual(len(w.sent("cast_ability")), 1)

    def test_incomplete_or_conflicting_attack_evidence_stays_unknown(self):
        for hero, change in (
            ("arivan", "ut.timed_attacks.list[2].damage_max=nil"),
            ("arivan", "ut.timed_attacks.list[2].vis_bans=F_FLYING"),
            ("arivan", "ut.main_script.update=function() end"),
            ("wilbur", "E.entities[ut.entity].custom_attack.disabled=true"),
            ("wilbur", "E.entities[ut.entity].custom_attack.range_sets={}"),
            ("wilbur", "E.entities[ut.entity].custom_attack.range_sets={{0,0}}"),
            ("wilbur", "E.entities[ut.entity].main_script.update=nil"),
            ("wilbur", "E.entities[ut.entity].custom_attack.vis_bans=nil"),
            ("elves_denas", "E.entities[ut.guards_template].ranged={}"),
            ("elves_denas", "E.entities[ut.guards_template].main_script.update=nil"),
            ("elves_denas", "E.entities[ut.guards_template]=nil"),
        ):
            with self.subTest(hero=hero, change=change):
                ab = native("kr3", ultimate(hero) + change + """
return _REAL_JSON.encode(call("get_state").abilities[1])
""")
                self.assertNotIn("can_hit_air", ab)

    def test_only_reliable_air_spells_count_as_unused_at_a_flying_leak(self):
        for hero in ("elves_denas", "arivan", "faustus", "lilith", "phoenix", "wilbur"):
            with self.subTest(hero=hero):
                events = native("kr3", ultimate(hero) + """
local e=enemy("enemy_perython",70)
call("get_state")
require("hump.signal").emit("enemy-reached-goal",e)
return _REAL_JSON.encode(call("get_events").events)
""")
                rec = BlackboxRecorder()
                rec.record_events(events)
                report = rec.analyze()
                leak, = report["leak_events"]
                self.assertEqual(leak["ready_abilities"], ["power_3"])
                self.assertEqual(leak["ready_air_abilities"], ["power_3"] if AIR[hero] else [])
                self.assertEqual("UNUSED_ABILITIES_AT_LEAK" in report["root_causes"], bool(AIR[hero]))
