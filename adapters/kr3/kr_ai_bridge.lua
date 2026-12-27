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

-- KR3 has power_1 (Thunderbolt), power_2 (Reinforcements), and power_3 (Hero Ultimate).
local M = BridgeCore.create({
	default_game_id = "kr3",
	ability_specs = {
		{ slot = 1, key = "power_1", id = "power_1", kind = "spell", upgrade_class = "thunder" },
		{ slot = 2, key = "power_2", id = "power_2", kind = "reinforcements", upgrade_class = "reinforcements" },
		{ slot = 3, key = "power_3", id = "power_3", kind = "hero_ultimate" },
	},
})

-- Register native global hook expected by main.lua and all/game.lua
custom_script = M
return M
