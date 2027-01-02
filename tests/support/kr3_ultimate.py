"""KR3 native hero initialization and desktop spell button on the offline L02 board."""

from tests.support.luajit import ENEMY_ON_PATH


def ultimate(hero, rank=0):
    return f'local hero_name,rank="{hero}",{rank}\n' + ENEMY_ON_PATH + """
package.loaded.utf8={}
local GG=require("game_gui")
GG.game,simulation.store=game,store
function GG:set_mode() end
-- Only the image size is needed for the native mask and cooldown view.
function KView:set_image() self.size={x=60,y=60} end
level_paths(2)
store.ts=store.tick_ts-0.25
store.selected_hero="hero_"..hero_name
local h=spawn(store.selected_hero)
local sk=h.hero.skills.ultimate
sk.level=rank
h.hero.level=10
h.hero.fn_level_up(h,store,true)
h.health.hp=h.health.hp_max
local road=P.paths[1][1][70]
h.pos,h.nav_rally.pos=road,road
gui.heroes={{hero_id=h.id}}
gui.list_heroes=function() return {h} end
GG.heroes=gui.heroes
local controller=sk.controller_name
local ut=E:get_template(controller)
local cast
function simulation:insert_entity(e)
    assert(not cast,"duplicate spell")
    cast=e
end
local btn=Power3Button:new()
gui.power_3=btn
btn:set_mode("default")
local params={ability_id="power_3",x=road.x,y=road.y}
"""
