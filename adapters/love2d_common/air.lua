-- Target eligibility, independent of readiness, range and target priority.
-- A missing result means the template doesn't tell us enough.
local bit = require("bit")
local Air = {}

local function permits_air(a)
	return bit.band(bit.bor(a.vis_bans or 0, a.damage_bans or 0), F_FLYING or 128) == 0
		and bit.band(a.vis_flags or 0, F_FRIEND or 1024) == 0
end

local function projectile(a, db)
	if not a or a.disabled or not permits_air(a) then return false end
	local e = db and db[a.bullet]
	local hit = e and (e.bullet or e.aura)
	return not hit or permits_air(hit)
end

function Air.shot(a, db)
	if a and a.bullet and a.bullet ~= "" then return projectile(a, db) end
end

-- Melee attacks may have no flying ban even though they cannot engage
-- fliers. Bolin's normal shot is a timed projectile.
function Air.unit(e, db)
	for _, list in ipairs({ e.ranged and e.ranged.attacks or {}, e.timed_attacks and e.timed_attacks.list or {} }) do
		for _, a in ipairs(list) do
			if type(a.max_range) == "number" and a.max_range > 0 and type(a.bullet) == "string"
				and a.bullet ~= "" and projectile(a, db) then return true end
		end
	end
	return false
end

-- Only the automatic basic attack contributes a continuous firing ellipse.
-- Don't count unpurchased powers, manual shots or a barrack's rally circle.
function Air.tower(e, db)
	if not e or not e.tower or e.tower_holder or e.tower.type == "build_animation" then return nil end
	local a = e.attacks and e.attacks.list and e.attacks.list[1]
	if not a or e.user_selection or not projectile(a, db) then return false end
	if not a.bullet or a.bullet == "" then return nil end
	return true
end

-- These scripted hits select by vis_flags/vis_bans and queue damage directly.
-- Missing or conditional attacks cannot establish reliable air coverage.
local function direct_air_hit(a)
	return a and not a.disabled and a.chance == 1 and type(a.damage_max) == "number" and a.damage_max > 0
		and type(a.vis_flags) == "number" and type(a.vis_bans) == "number"
		and bit.band(a.vis_flags, F_FRIEND) == 0 and bit.band(a.vis_bans, F_FLYING) == 0
end

local function runs_update(t, script)
	return script and type(script.update) == "function" and t.main_script and t.main_script.update == script.update
end

local function controller_air(t, db)
	local scripts = package.loaded.game_scripts
	if not scripts or not runs_update(t, scripts[t.template_name]) then return end
	if t.guards_template then
		-- KR3 game_scripts.lua:2589-2606. Only the summoned guards engage.
		local guard = db[t.guards_template]
		local melee = guard and guard.melee and guard.melee.attacks
		local common = package.loaded.scripts
		if melee and melee[1] and guard.soldier and runs_update(guard, common and common.soldier_reinforcement)
			and not guard.ranged and not guard.timed_attacks and not guard.custom_attack and not guard.attacks then
			return false
		end
	elseif t.entity and t.spawn_offsets and t.spawn_offsets[1] then
		-- S7915-7923, 7981-7984, 8038-8061. Each drone searches its own ranges.
		local child = db[t.entity]
		local a = child and child.custom_attack
		local range = a and a.range_sets and a.range_sets[1]
		if direct_air_hit(a) and runs_update(child, scripts[t.entity]) and (a.shoot_range or 0) > 0
			and type(range) == "table" and type(range[1]) == "number" and type(range[2]) == "number"
			and range[2] > range[1] then
			return true
		end
	elseif t.aura and t.timed_attacks then
		-- S3566-3590. Only this update bypasses the inherited area_attack
		-- damage_bans. Never extrapolate from an aura's trigger mask alone.
		local a = t.timed_attacks.list and t.timed_attacks.list[2]
		if runs_update(t, scripts.hero_arivan_ultimate) and direct_air_hit(a)
			and a.type == "area" and (a.max_range or 0) > 0 then
			return true
		end
	end
end

function Air.ability(out, store, db)
	if not db then return end
	if out.kind == "reinforcements" then
		-- all/scripts.lua:6314 selects re_current_1..3. patch_templates
		-- resolves these aliases after applying the stage upgrade cap.
		local value
		for i=1,3 do
			local s = db["re_current_" .. i]
			if not s then return end
			local current = Air.unit(s, db)
			if value ~= nil and value ~= current then return end
			value = current
		end
		out.can_hit_air = value
	elseif out.upgrade_class == "rain" then
		local b = db.power_fireball and db.power_fireball.bullet
		if not b then return end
		out.can_hit_air = permits_air(b)
		-- all/scripts.lua:6140,6195. Predict the first impact, before
		-- random spread and subsequent launches, using actual screen bounds.
		local top = store.visible_coords and store.visible_coords.top or REF_H
		if top and b.max_speed and b.max_speed > 0 then
			out.fall = { top = top, speed = b.max_speed, radius = b.damage_radius }
		end
	elseif out.upgrade_class == "thunder" then
		local t = db.power_thunder_control
		if t then out.can_hit_air = permits_air(t) end
	elseif out.controller_name then
		local t = db[out.controller_name]
		if t and t.vis_bans ~= nil then
			out.can_hit_air = permits_air(t)
		elseif t and t.bullet and db[t.bullet] then
			out.can_hit_air = projectile(t, db)
		elseif t and out.kind == "hero_ultimate" then
			out.can_hit_air = controller_air(t, db)
		end
	end
end

-- Time to the last node in automatic AA range on the flier's own
-- subpath. Share the reverse scan for the current poll only, so a sell,
-- tower block or upgrade is reflected immediately. Never bridge portals.
function Air.window_reader(store, db, U)
	local fire, cache = {}, {}
	for _, e in pairs(store.entities) do
		if e.tower and e.pos and not e.tower.blocked and e.attacks and not e.attacks.hide_range
			and (e.attacks.range or 0) > 0 and Air.tower(e, db) then
			local offset = e.tower.range_offset or {}
			fire[#fire+1] = { x=e.pos.x+(offset.x or 0), y=e.pos.y+(offset.y or 0), range=e.attacks.range }
		end
	end
	return function(nodes, last)
		if #fire == 0 or not (U and U.is_inside_ellipse) then return nil end
		if cache[nodes] ~= nil then return cache[nodes] end
		for i=last,1,-1 do
			for _, tower in ipairs(fire) do
				if U.is_inside_ellipse(nodes[i], tower, tower.range) then
					cache[nodes] = i
					return i
				end
			end
		end
		cache[nodes] = false
	end
end

return Air
