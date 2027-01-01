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
