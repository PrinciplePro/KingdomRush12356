"""Shared native reinforcement button, zone, ground target and retreat fixtures."""

from tests.support.luajit import ENEMY_ON_PATH

SAFE = ["leak_danger", "hero_died", "hero_ready", "life_lost", "tower_blocked", "tower_destroyed"]
POINTS = {"kr1": (742, 514), "kr2": (671, 261), "kr3": (821, 469)}


def spec(game="kr1", **changes):
    x, y = POINTS[game]
    return dict(type="reinforcements", ability_id="power_2", slot=2, condition="blocked_ground",
                path_index=1, node_min=68, node_max=75, x=x, y=y, radius=32,
                min_enemies=1, max_actions=1) | changes


# Real GUI classes and native fire/set_mode/is_disabled. Only stub the renderer,
# GUI mouse reset and insertion sink. Use intentionally different game and tick clocks.
SETUP = """
package.loaded.utf8={}
local GG=require("game_gui")
local btn={mode="default", cooldown_time=10, cooldown_view={scale={}}, mask={}, animations={cooldown={}},
    enable=function(self) self._disabled=false end, disable=function(self) self._disabled=true end}
setmetatable(btn,{__index=Power2Button})
gui.power_2=btn
GG.game=game
function GG:set_mode() end
local spawned={}
function simulation:insert_entity(e)
    spawned[#spawned+1]={name=e.template_name,center=e.nav_rally.center}
end
store.ts=store.tick_ts-0.25
local clock=simulation.do_tick
simulation.do_tick=function()
    clock()
    store.ts=store.tick_ts-0.25
end
level_paths(2)
""" + ENEMY_ON_PATH + """
local kind=({kr1="enemy_brigand",kr2="enemy_desert_wolf_small",kr3="enemy_gnoll_reaver"})[KR_GAME]
local e=enemy(kind,70)
local ally=spawn(E.entities.tower_barrack_1.barrack.soldier_type)
ally.pos=e.pos
ally.health.hp=ally.health.hp_max
local function block_unit() e.enemy.blockers={ally.id} end
advance=function(i) if i==1 then block_unit() end end
"""
HERO = """
local h=spawn(({kr1="hero_magnus",kr2="hero_wizard",kr3="hero_veznan"})[KR_GAME])
h.hero.fn_level_up(h,store)
h.health.hp,h.health.hp_max=100,100
h.pos=P.paths[1][1][40]
h.nav_rally.pos=h.pos
assert(h.id==6)
"""
RETREAT = dict(type="hero_retreat", hero_id=6, hp_lte=.4, to=dict(x=742, y=514), max_actions=1)


def during_settlement(change):
    return f"""
local step=simulation.do_tick
simulation.do_tick=function()
    step()
    if store.paused then {change} end
end
"""
