"""Native temporary masks, observed enemy facts and read-only old note isolation."""

import json
import tempfile
import unittest

from tactics.advisor import summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.notes import load_note, update_note_from_analysis
from tests.support.luajit import ENEMY_ON_PATH, SPRITE_FRAMES, native


_FIELD = ENEMY_ON_PATH + """
level_paths(2)
store.wave_group_number=1
"""

_EFFECT = """
local sys=require("systems").main_script
local e=enemy(name,30)
local m=E:create_entity(mod)
m.modifier.target_id=e.id
local before=call("get_state")
local initial=e.vis.bans
sys:on_queue(m,store,true)
store.entities[m.id]=m
assert(sys:on_insert(m,store))
assert(e.vis.bans~=initial)
local during=call("get_state")
sys:on_queue(m,store,false)
sys:on_remove(m,store)
store.entities[m.id]=nil
assert(e.vis.bans==initial)
return _REAL_JSON.encode({before,during,call("get_state")})
"""


def effect(game, name, mod):
    return native(game, _FIELD + f"local name,mod='{name}','{mod}'\n" + _EFFECT)


class EnemyImmunities(unittest.TestCase):
    def test_real_modifiers_first_contact_recovery_and_next_attempt(self):
        for game, name, mod, tags in (
            ("kr1", "enemy_spider_big", "mod_teleport_arcane", ["poison"]),
            ("kr2", "enemy_desert_wolf_small", "mod_xerxes_teleport", []),
            ("kr3", "enemy_gnoll_reaver", "mod_teleport_wild_magus", []),
            ("kr1", "enemy_dark_knight", "mod_thorn", []),
            ("kr3", "enemy_gnoll_reaver", "mod_timelapse", []),
        ):
            with self.subTest(mod=mod), tempfile.TemporaryDirectory() as tmp:
                before, during, after = effect(game, name, mod)
                for state in (before, during, after):
                    threat = summarize_state(state)["top_threats"][0]
                    self.assertEqual(threat.get("immune_to", []), tags)
                    self.assertNotIn("stealth", threat)
                    self.assertEqual(bool(threat.get("stunned")), state is during)
                    self.assertEqual(bool(threat.get("ranged_untargetable")), state is during and mod != "mod_thorn")

                rec = BlackboxRecorder()
                rec.record_state(during)  # This enemy has never been seen without the modifier.
                self.assertEqual(rec.observed_enemies[name].get("immune_to", []), tags)
                rec.record_poll(after)
                rec.record_poll(during)
                self.assertEqual(rec.observed_waves["1"]["by_path"]["1"], {name: 1})
                update_note_from_analysis(rec.analyze(), data_dir=tmp)
                fresh = BlackboxRecorder()
                fresh.record_state(before)
                fresh.record_poll(during)
                fresh.record_state(after)
                update_note_from_analysis(fresh.analyze(), data_dir=tmp)
                note = load_note(**fresh.key, data_dir=tmp)
                self.assertEqual(note["attempts_count"], 2)
                self.assertEqual(note["observed_enemies"][name].get("immune_to", []), tags)
                self.assertTrue(note["observed_enemies"][name]["immunity_verified"])

    def test_umbra_phase_burrowing_and_authentic_immunities(self):
        spawn, walking = native("kr2", _FIELD + SPRITE_FRAMES + """
local e=enemy("enemy_umbra_piece",30)
enemy("enemy_tremor",40)
enemy("enemy_bloodshell",50)
local first=call("get_state")
assert(e.vis.bans==F_ALL)
local co=coroutine.create(e.main_script.update)
for i=1,400 do
    tick()
    assert(coroutine.resume(co,e,store))
    if e.vis.bans==e.vis.bans_walking then
        return _REAL_JSON.encode({first,call("get_state")})
    end
    frames(e)
end
error("Umbra piece never entered its walking phase")
""")
        rec = BlackboxRecorder()
        rec.record_state(spawn)
        piece = rec.observed_enemies["enemy_umbra_piece"]
        self.assertNotIn("immune_to", piece)
        self.assertNotIn("immunity_verified", piece)
        for e in spawn["enemies"]:
            self.assertNotIn("stealth", e)
        self.assertNotIn("immune_to", rec.observed_enemies["enemy_tremor"])
        self.assertEqual(rec.observed_enemies["enemy_bloodshell"]["immune_to"], ["drill", "explosion"])
        rec.record_poll(walking)
        rec.record_poll(spawn)  # An unknown spawn phase cannot erase earlier walking evidence.
        self.assertEqual(piece["immune_to"], ["bleed", "poison", "polymorph", "teleport", "twister"])
        banshee = native("kr3", _FIELD + """
local e=enemy("enemy_twilight_scourger_banshee",40)
assert(e.health.immune_to==DAMAGE_ALL_TYPES)
return _REAL_JSON.encode(call("get_state").enemies[1])
""")
        self.assertNotIn("stealth", banshee)
        self.assertTrue(banshee["immunity_verified"])
        self.assertTrue({"true", "physical", "magical", "explosion", "raggify"} <= set(banshee["immune_to"]))

    def test_native_polymorph_and_genuine_invisibility(self):
        troll = native("kr1", _FIELD + """
local e=enemy("enemy_troll",30)
local m=E:create_entity("mod_polymorph_sorcerer")
m.modifier.target_id=e.id
store.damage_queue={}
simulation.queue_remove_entity=function(self,obj) store.entities[obj.id]=nil end
assert(m.main_script.insert(m,store))
assert(e.vis.bans==F_ALL)
return _REAL_JSON.encode(call("get_state").enemies[1])
""")
        self.assertNotIn("stealth", troll)
        self.assertNotIn("immune_to", troll)
        self.assertTrue(troll["ranged_untargetable"])
        states = effect("kr2", "enemy_desert_wolf_small", "mod_xerxes_invisibility")
        for i, state in enumerate(states):
            enemy = state["enemies"][0]
            self.assertEqual(bool(enemy.get("stealth")), i == 1)
            self.assertNotIn("immune_to", enemy)

    def test_nightscale_hide_and_blacksurge_temporary_damage_mask(self):
        for name in ("enemy_nightscale", "enemy_blacksurge"):
            with self.subTest(enemy=name):
                during, after = native("kr2", _FIELD + SPRITE_FRAMES + f'local name="{name}"\n' + """
local e=enemy(name,45)
local co=coroutine.create(e.main_script.update)
e.health.hp=math.floor(e.health.hp_max*0.2)
store.tick_ts=50
tick()
assert(coroutine.resume(co,e,store))
assert(e.vis.bans~=0)
if name=="enemy_blacksurge" then assert(e.health.immune_to~=0) end
local first=call("get_state")
for i=1,600 do
    frames(e)
    tick()
    assert(coroutine.resume(co,e,store))
    if e.vis.bans==0 and e.health.immune_to==0 then
        return _REAL_JSON.encode({first,call("get_state")})
    end
end
error("Enemy did not exit its hidden phase")
""")
                self.assertEqual(bool(during["enemies"][0].get("stealth")), name == "enemy_nightscale")
                self.assertNotIn("stealth", after["enemies"][0])
                rec = BlackboxRecorder()
                rec.record_state(during)
                self.assertNotIn("immune_to", rec.observed_enemies[name])
                rec.record_poll(after)
                self.assertNotIn("immune_to", rec.observed_enemies[name])

    def test_older_v2_labels_quarantined_in_memory_only(self):
        name = "enemy_dark_knight"
        normal, _, _ = effect("kr1", name, "mod_thorn")
        rec = BlackboxRecorder()
        rec.record_state(normal)
        with tempfile.TemporaryDirectory() as tmp:
            _, path = update_note_from_analysis(rec.analyze(), data_dir=tmp)
            old = json.loads(path.read_bytes())
            row = old["observed_enemies"][name]
            row.pop("immunity_verified")
            row["immune_to"] = ["stun", "thorn"]
            original = json.dumps(old).encode()
            path.write_bytes(original)
            stamp = path.stat().st_mtime_ns
            note = load_note(**rec.key, data_dir=tmp)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (original, stamp))
            self.assertEqual(note["legacy"]["unverified_immunities"][name], ["stun", "thorn"])
            self.assertNotIn("immune_to", note["observed_enemies"][name])
            self.assertEqual(note["observed_enemies"][name]["hp_max"], row["hp_max"])
            updated, _ = update_note_from_analysis(rec.analyze(), data_dir=tmp)
            self.assertNotIn("immune_to", updated["observed_enemies"][name])
            self.assertTrue(updated["observed_enemies"][name]["immunity_verified"])
            self.assertEqual(updated["legacy"], note["legacy"])
