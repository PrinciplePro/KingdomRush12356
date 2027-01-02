-- adapters/kr3/kr_ai_bridge.lua
-- Thin adapter for KR3 (Kingdom Rush Origins, Steam AppID 816340).
-- Loaded via `-custom_script kr_ai_bridge` + LUA_PATH (0 bytes modified in game dir).

local function load_bridge_core()
	local ok, core = pcall(require, "bridge_core")
	if ok and type(core) == "table" and type(core.create) == "function" then
		return core
	end
	local info = debug.getinfo(1, "S")
	local src = info and info.source or ""
	if string.sub(src, 1, 1) == "@" then
		local dir = string.match(string.sub(src, 2), "^(.*)[/\\][^/\\]+$")
		if dir then
			return dofile(dir .. "/../love2d_common/bridge_core.lua")
		end
	end
	error("Failed to load love2d_common/bridge_core.lua: " .. tostring(core))
end

local BridgeCore = load_bridge_core()

-- Only classify a rejection after the controller's own predicate has vetoed the cast.
-- These predicates check the point alone (kr3/game_scripts.lua:2584-7632).
local terrain_only = {
	hero_elves_archer_ultimate = true, hero_elves_denas_ultimate = true,
	hero_arivan_ultimate = true, hero_faustus_ultimate = true, hero_bravebark_ultimate = true,
	hero_xin_ultimate = true, hero_catha_ultimate = true, hero_veznan_ultimate = true,
	hero_lilith_ultimate = true, hero_bruce_ultimate = true, hero_phoenix_ultimate = true,
}

local function ultimate_rejection(name, gate, x, y, P, GR)
	local scripts = package.loaded.game_scripts
	local function matches(key)
		local script = scripts and scripts[key]
		return script and script.can_fire_fn == gate
	end
	-- Lynn uses Reg'son's predicate (game_templates.lua:6365). The enemy's
	-- own path node and hit offset are part of eligibility, not point terrain.
	if matches("hero_regson_ultimate") or matches("hero_durax_ultimate") then
		return "NO_VALID_ENEMY", "No eligible clickable enemy in the power_3 target area"
	elseif matches("hero_rag_ultimate") then
		-- S5763-5774 short circuits here before testing enemies, including
		-- their own terrain. Do not duplicate the enemy search or change the point.
		if not P:valid_node_nearby(x, y, nil, NF_RALLY) or not GR:cell_is_only(x, y, TERRAIN_LAND) then
			return "INVALID_TERRAIN", "power_3 requires land only and a nearby rally node"
		end
		return "NO_VALID_ENEMY", "No eligible ground enemy on land in the power_3 target area"
	elseif terrain_only[name] and (not scripts or matches(name)) then
		return "INVALID_TERRAIN", "Choose a point that meets this hero's terrain and path requirements"
	end
	return "INVALID_TARGET", "The hero's native power_3 check rejected this target"
end

-- KR3 has power_1 (Thunderbolt), power_2 (Reinforcements), and power_3 (Hero Ultimate).
local M = BridgeCore.create({
	default_game_id = "kr3",
	ultimate_rejection = ultimate_rejection,
	ability_specs = {
		{ slot = 1, key = "power_1", id = "power_1", kind = "spell", upgrade_class = "thunder" },
		{ slot = 2, key = "power_2", id = "power_2", kind = "reinforcements", upgrade_class = "reinforcements" },
		{ slot = 3, key = "power_3", id = "power_3", kind = "hero_ultimate" },
	},
})

-- Register native global hook expected by main.lua and all/game.lua
custom_script = M
return M
