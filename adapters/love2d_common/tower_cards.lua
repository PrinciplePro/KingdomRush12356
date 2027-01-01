-- Cold, read-only projections of the patched entity templates. Menu membership
-- determines what is offered. Script bindings below only explain those options.
local bit = require("bit")
local Cards = {}

local function curve(base, inc, levels)
	if not inc or inc == 0 or not levels then return base end
	local values = {}
	for i = 1, levels do values[i] = (base or 0) + i * inc end
	return values
end

-- U.predict_damage and the damage system use flags, not a single enum.
-- Strip FX flags and preserve the difference between physical and true hits.
local function damage_type(mask)
	if not mask then return nil end
	if bit.band(mask, DAMAGE_EAT) ~= 0 then return "eat" end
	if bit.band(mask, DAMAGE_INSTAKILL) ~= 0 then return "instakill" end
	if bit.band(mask, DAMAGE_POISON) ~= 0 then return "poison" end
	if bit.band(mask, DAMAGE_TRUE) ~= 0 then return "true" end
	if bit.band(mask, DAMAGE_PHYSICAL) ~= 0 then return "physical" end
	if bit.band(mask, DAMAGE_MAGICAL) ~= 0 then return "magical" end
	if bit.band(mask, DAMAGE_EXPLOSION) ~= 0 then return "explosion" end
	if bit.band(mask, DAMAGE_ELECTRICAL) ~= 0 then return "electrical" end
	if bit.band(mask, DAMAGE_MAGICAL_ARMOR) ~= 0 then return "magic_armor_reduction" end
end

local function damage(out, d, levels, inc)
	if not d then return end
	local kind = damage_type(d.damage_type)
	if not kind then return end
	inc = inc or d.damage_inc
	local lo = d.damage_min_levels or d.damage_levels or curve(d.damage_min, d.damage_min_inc or inc, levels)
	local hi = d.damage_max_levels or d.damage_levels or curve(d.damage_max, d.damage_max_inc or inc, levels)
	if kind == "instakill" or kind == "eat" then
		out.damage_type = kind
	elseif hi and hi ~= 0 then
		out.damage_type, out.damage_min, out.damage_max = kind, lo, hi
		if bit.band(d.damage_type, DAMAGE_NO_KILL) ~= 0 then out.nonlethal = true end
		if d.damage_same_target_inc then
			out.same_target_inc, out.same_target_max = d.damage_same_target_inc, d.damage_same_target_max
		end
		if kind == "explosion" or kind == "electrical" then out.armor_factor = 0.5 end
	end
	if d.damage_radius and d.damage_radius > 0 then
		out.radius = curve(d.damage_radius, d.damage_radius_inc, levels)
	end
	if d.damage_every or (d.cycle_time and d.duration and d.duration > 0) then
		out.tick_sec = d.damage_every or d.cycle_time
	end
end

local function targets(out, a, melee)
	local bans = bit.bor(a.vis_bans or 0, a.damage_bans or 0)
	local flags = a.vis_flags or 0
	out.can_hit_air = not melee and bit.band(bans, F_FLYING) == 0
	if bit.band(bans, F_BOSS) ~= 0 then out.excludes_boss = true end
	if bit.band(bans, F_CLIFF) ~= 0 then out.excludes_cliff = true end
	if bit.band(bans, F_WATER) ~= 0 then out.excludes_water = true end
	if bit.band(bans, F_FREEZE) ~= 0 then out.excludes_frozen = true end
	for _, spec in ipairs({
		{F_POISON,"poison"}, {F_STUN,"stun"}, {F_TELEPORT,"teleport"},
		{F_POLYMORPH,"polymorph"}, {F_INSTAKILL,"instakill"}, {F_BLOOD,"bleed"},
		{F_DISINTEGRATED,"disintegrate"}, {F_EAT,"eat"},
		{F_THORN, KR_GAME == "kr1" and "thorn" or (KR_GAME == "kr2" and "twister" or "raggify")},
		{F_DRILL, KR_GAME == "kr2" and "drill" or "drider_poison"},
	}) do
		if bit.band(flags, spec[1]) ~= 0 then out.excludes_immune_to = spec[2] end
	end
end

local function effect(db, name, levels)
	local e = db[name]
	if not e then return nil end
	local a = e.aura or e.modifier
	local out = { template = name }
	if a then
		out.duration_sec = a.durations or curve(a.duration, a.duration_inc, levels)
		if out.duration_sec == -1 then out.duration_sec = nil end
		out.radius, out.min_targets, out.max_targets = a.radius, a.min_count, curve(a.max_count, a.max_count_inc, levels)
		out.cooldown_sec, out.hit_delay_sec = a.cooldown, a.hit_time
		targets(out, a)
		if not e.aura then out.can_hit_air = nil end
		damage(out, a, levels)
	end
	damage(out, e.dps or e, levels)
	if name == "mod_ray_arcane" then
		-- game_scripts L7652–7656 splits one total roll over the ticks.
		out.tick_sec, out.split_over_duration = nil, true
	end
	if e.range_factor then out.range_factor = curve(e.range_factor, e.range_factor_inc, levels) end
	if e.slow then out.speed_factor = e.slow.factor end
	if e.hps then
		local h = e.hps
		out.heal_min = curve(h.heal_min, h.heal_min_inc or h.heal_inc, levels)
		out.heal_max = curve(h.heal_max, h.heal_max_inc or h.heal_inc, levels)
		if h.heal_every and h.heal_every < 1e6 then out.heal_every_sec = h.heal_every end
	end
	out.max_times_applied = e.max_times_applied
	out.received_damage_factor, out.inflicted_damage_factor = e.received_damage_factor, e.inflicted_damage_factor
	if e.attack and e.attack.damage_factor then
		out.damage_fraction, out.radius, out.tick_sec = e.attack.damage_factor, e.attack.max_range, e.ray_cooldown
		damage(out, db[e.attack.bullet].bullet, levels)
		out.damage_type = damage_type(db[e.attack.bullet].bullet.damage_type)
	end
	if e.aura then
		if a.mod then out.modifier = effect(db, a.mod, levels) end
		if a.mods then
			out.modifiers = {}
			for _, mod in ipairs(a.mods) do table.insert(out.modifiers, effect(db, mod, levels)) end
		end
	end
	return out
end

local function attack(db, a, levels, melee, bullet, inc)
	local out = {
		cooldown_sec = curve(a.cooldown_base or a.cooldown, a.cooldown_inc, levels),
		range = a.range or curve(a.max_range, a.range_inc, levels),
		min_range = a.min_range, min_targets = a.min_count, max_targets = a.count,
	}
	if out.range == 0 then out.range = nil end
	if out.min_range == 0 then out.min_range = nil end
	if out.max_targets == 0 then out.max_targets = nil end
	if a.duration and a.duration > 0 then out.duration_sec = a.duration end
	targets(out, a, melee)
	if a.chance and a.chance < 1 then out.chance = curve(a.chance, a.chance_inc, levels) end
	local name = bullet or a.bullet
	local entity = db[name]
	local b = entity and entity.bullet
	local mod = a.mod or a.spell
	if b then
		out.projectile = name
		local child = db[b.fragment_name]
		damage(out, child and child.bullet or b, levels, inc)
		mod = mod or b.mod
		if entity.bounce_damage_min then
			local factor = require("upgrades"):get_upgrade("engineer_efficiency") and 1 or entity.bounce_damage_factor
			out.damage_min = math.floor(entity.bounce_damage_min * factor)
			out.damage_max = math.floor(entity.bounce_damage_max * factor)
			out.damage_type = damage_type(db[mod].dps.damage_type)
			out.armor_factor = 0.5
		end
		if b.mods then
			out.modifiers = {}
			for _, key in ipairs(b.mods) do table.insert(out.modifiers, effect(db, key, levels)) end
		end
		local decal = db[b.hit_decal]
		out.payload = effect(db, b.payload or b.hit_payload or (decal and decal.aura and b.hit_decal), levels)
	elseif entity and entity.aura then
		out.area = effect(db, name, levels)
	else
		damage(out, a, levels)
		out.area = effect(db, a.aura, levels)
	end
	if mod then
		out.modifier = effect(db, type(mod) == "table" and mod[1] or mod, levels)
		if not out.damage_type and out.modifier and out.modifier.damage_max then
			out.damage_type = out.modifier.damage_type
			out.damage_min, out.damage_max = out.modifier.damage_min, out.modifier.damage_max
			out.armor_factor, out.nonlethal = out.modifier.armor_factor, out.modifier.nonlethal
		end
		if out.modifier and out.modifier.heal_min then out.can_hit_air = nil end
	end
	if a.instakill then out.damage_type = "instakill" end
	if out.area and out.area.can_hit_air == false then out.can_hit_air = false end
	return out
end

local function unit(db, s, levels)
	local h = s.health or {}
	local card = { template = s.template_name, hp_max = curve(h.hp_max, h.hp_inc, levels),
		armor = curve(h.armor, h.armor_inc, levels), magic_armor = h.magic_armor }
	local melee = s.melee and s.melee.attacks[1]
	if melee and not melee.disabled then
		card.melee = attack(db, melee, levels, true)
		if melee.shared_cooldown then card.melee.cooldown_sec = s.melee.cooldown end
	end
	local ranged = (s.ranged and s.ranged.attacks[1]) or (s.attacks and s.attacks.list[1])
	if ranged and not ranged.disabled then card.ranged = attack(db, ranged, levels) end
	return card
end

-- Only where game_scripts links a power by a local slot instead of power_name.
-- In particular musketeer.shrapnel.attack_idx points at a sniper variant!
local script_slots = {
	arcane_wizard = { disintegrate=2, teleport=3 }, sorcerer = { polymorph=2 },
	bfg = { missile=2, cluster=3 }, tesla = { bolt=1, overcharge=2 },
	totem = { weakness=2, silence=3 }, crossbow = { multishot=2, eagle=3 },
	archmage = { twister=2, blast=1 }, necromancer = { pestilence=2 },
	dwaarp = { lava=2, drill=3 }, neptune = { ray=1 }, sunray = { ray=1 },
}

local function soldier_power(db, s, key, n)
	local h = s.health or {}
	if h.armor_power_name == key then return { armor=curve(h.armor, h.armor_inc, n) } end
	if h.power_name == key then return { hp_max=curve(h.hp_max, h.hp_inc, n) } end
	for _, field in ipairs({"dodge", "pickpocket", "revive"}) do
		local v = s[field]
		if v and v.power_name == key then
			return { chance=curve(v.chance, v.chance_inc, n), steal_min=v.steal_min, steal_max=v.steal_max,
				health_recover=curve(v.health_recover, v.health_recover_inc, n),
				counter=v.counter_attack and attack(db, v.counter_attack, n, true) }
		end
	end
	local timed = s.timed_attacks and s.timed_attacks.list
	if key == "circle" or key == "eerie" or key == "blade_dance" then
		local a = timed[key == "eerie" and 2 or 1]
		local stats = attack(db, a, n)
		stats.range = curve(a.max_range, a.max_range_inc, n)
		if key == "blade_dance" then
			local p = s.powers[key]
			stats.hits, stats.damage_min, stats.damage_max = p.hits, p.damage_min, p.damage_max
			stats.damage_type = damage_type(a.damage_type)
		end
		return stats, true
	end
	if key == "oak" then return attack(db, s.ranged.attacks[2], n) end
	local stats
	for _, field in ipairs({"melee", "ranged", "timed_actions", "attacks"}) do
		local group = s[field]
		for _, a in ipairs(group and (group.attacks or group.list) or {}) do
			if a.power_name == key then
				local row = attack(db, a, n, field == "melee")
				if a.shared_cooldown then row.cooldown_sec = group.cooldown end
				if a.burst_inc then row.shots = curve(a.burst, a.burst_inc, n) end
				if not stats then stats = row
				elseif a.instakill then stats.instakill = row end
			end
		end
	end
	return stats, s.attacks ~= nil and stats ~= nil
end

local function power_stats(db, e, s, key, p)
	local n, kind = p.max_level, e.tower.type
	if p.aura then return effect(db, p.aura, n), true end
	if p.mod then return effect(db, p.mod, n) end
	if key == "elemental" or key == "rider" or key == "nature" or key == "frankie" then
		local summon = unit(db, s, n)
		summon.respawn_sec = s.health.dead_lifetime
		if key == "frankie" then
			local m = s.melee.attacks[1]
			summon.armor, summon.melee.cooldown_sec = s.health.armor_lvls, m.cooldown_lvls
			summon.melee.damage_min, summon.melee.damage_max = m.damage_min_lvls, m.damage_max_lvls
		end
		if p.entity then summon.spawn_sec = db[p.entity].attacks.list[1].spawn_time end
		return { summon = summon }
	end
	if p.entity then return attack(db, db[p.entity].attacks.list[1], n), true end
	if key == "sentinel" then
		local sentinel = db.high_elven_sentinel
		local a = sentinel.ranged.attacks[1]
		local row = attack(db, a, n)
		row.charge_sec, row.max_shots, row.launch_range = sentinel.charge_time, a.max_shots, a.launch_range
		return row, true
	end
	local list = e.attacks and e.attacks.list or {}
	if key == "reduce_cooldown" then return { cooldown_sec=p.values } end
	if key == "lightning" then return attack(db, list[1], n) end
	local a = list[p.attack_idx or (script_slots[kind] or {})[key]]
	for _, candidate in ipairs(list) do
		if candidate.power_name == key then a = candidate; break end
	end
	if not a then
		if s then return soldier_power(db, s, key, n) end
		return nil
	end
	local row = attack(db, a, n, false, a.bullets and a.bullets[1], p.damage_inc)
	if p.cooldown_base then row.cooldown_sec = curve(p.cooldown_base, p.cooldown_inc, n) end
	if p.cooldowns then row.cooldown_sec = p.cooldowns end
	if p.target_count then row.max_targets = p.target_count end
	if p.max_count_base then
		row.max_targets = curve(p.max_count_base, p.max_count_inc, n)
		row.area.max_targets = row.max_targets
	end
	if a.bullets then
		row.long_shot = attack(db, a, n, false, a.bullets[2])
		if a.cooldowns then row.long_shot.cooldown_sec = a.cooldowns[2] end
	end
	if key == "sniper" then
		row.instakill_chance = curve(0, p.instakill_chance_inc, n)
		row.bonus_max_hp_fraction = curve(0, p.damage_factor_inc, n)
	elseif key == "missile" and a.range_base then
		row.range = curve(a.range_base, a.range_base * p.range_inc_factor, n)
		row.cooldown_flying_sec = a.cooldown_flying
	elseif key == "cluster" then
		row.fragments = curve(p.fragment_count_base, p.fragment_count_inc, n)
	elseif key == "shrapnel" then row.shots = a.loops
	elseif key == "bolt" then
		row.max_targets = curve(p.jumps_base, p.jumps_inc, n)
	elseif key == "overcharge" then row.cooldown_sec = list[1].cooldown
	elseif key == "multishot" then row.shots = curve(a.shots, a.shots_inc, n)
	elseif key == "eagle" then
		row.range = curve(a.range, a.range_inc, n)
		row.critical_chance = curve(list[1].critical_chance, list[1].critical_chance_inc, n)
		row.can_hit_air = nil
	elseif key == "blast" then
		row = attack(db, a, n, false, a.payload_bullet)
		row.chance = a.payload_chance
	elseif key == "drill" then row.damage_type = "instakill"
	elseif key == "twister" then
		local twister = db[a.bullet]
		row.max_targets = curve(twister.enemies_max, twister.enemies_inc, n)
		row.radius, row.chance = twister.pickup_range, nil
	elseif key == "sentence" then
		row.chance, row.long_shot.chance = p.chances[1], p.chances[2]
	elseif key == "clobber" then
		row.damage_type = damage_type(a.damage_type)
		row.damage_min, row.damage_max = p.damage_values, p.damage_values
		row.stun_sec, row.stun_chances = p.stun_durations, a.stun_chances
	elseif key == "eldritch" then row.primary_damage_type = "eat"
	end
	-- These are on-hit enhancements or a manually charged point attack.
	-- The remaining timed tower attacks set ts=tick_ts on first purchase.
	return row, key ~= "bolt" and key ~= "overcharge" and key ~= "blast"
		and key ~= "ray" and key ~= "razor_edge"
end

-- Special menus do not always use the regular <tower>_<power> prefix.
local special_keys = {
	sunray={ray="SPECIAL_SUNRAY_UPGRADE"}, neptune={ray="SPECIAL_NEPTUNE_TOWER_UPGRADE"},
	archer_dwarf={barrel="SPECIAL_DWARF_TOWER1_UPGRADE_1", extra_damage="SPECIAL_DWARF_TOWER1_UPGRADE_2"},
	barrack_dwarf={hammer="SPECIAL_DWARF_BARRACKS_UPGRADE_1", armor="SPECIAL_DWARF_BARRACKS_UPGRADE_2",
		beer="SPECIAL_DWARF_BARRACKS_UPGRADE_3"},
	pirate_watchtower={reduce_cooldown="SPECIAL_PIRATES_WATCHTOWER_UPGRADE_1", parrot="SPECIAL_PIRATES_WATCHTOWER_UPGRADE_2"},
	frankenstein={lightning="SPECIAL_TOWER_FRANKENSTEIN_UPGRADE_1", frankie="SPECIAL_TOWER_FRANKENSTEIN_UPGRADE_2"},
	pixie={cream="ELVES_TOWER_PIXIE_UPGRADE1", total="ELVES_TOWER_PIXIE_UPGRADE2"},
	baby_ashbite={blazing_breath="ELVES_BABY_ASHBITE_FIREBREATH", fiery_mist="ELVES_BABY_ASHBITE_SMOKEBREATH"},
}

local function power_card(db, e, s, key, p, msg)
	local prefix = (e.info and e.info.i18n_key) or string.upper(e.template_name)
	local kind = e.tower.type
	if kind == "drow" then prefix = "ELVES_TOWER_DROW" end
	if kind == "faerie_dragon" then prefix = prefix .. "_UPGRADE" end
	local base = (special_keys[kind] or {})[key] or prefix .. "_" .. string.upper(p.name or key)
	local out = { level=p.level, prices={}, descriptions={}, name=msg(base .. "_NAME") or msg(base .. "_NAME_1") }
	for i = 1, p.max_level do
		out.prices[i] = i == 1 and p.price_base or p.price_inc
		local desc = msg(base .. "_DESCRIPTION_" .. i) or msg(base .. "_SMALL_DESCRIPTION_" .. i)
		if desc then out.descriptions[#out.descriptions+1] = desc end
	end
	if #out.descriptions == 0 then out.descriptions = nil end
	local stats, wait = power_stats(db, e, s, key, p)
	out.stats = stats
	if stats then out.first_full_cooldown = wait == true end
	return out
end

local function describe(db, menus, msg, e, repair)
	local t, b = e.tower, e.barrack
	local list = e.attacks and e.attacks.list or {}
	local items = (menus[t.type] or {})[t.level] or {}
	local s = b and db[b.soldier_type]
	local card = { template=e.template_name, repair_cost=repair, range=e.attacks and e.attacks.range }
	if t.damage_factor and t.damage_factor ~= 1 then card.damage_factor = t.damage_factor end
	local prefix = (e.info and e.info.i18n_key) or string.upper(e.template_name)
	card.name, card.description = msg(prefix .. "_NAME"), msg(prefix .. "_DESCRIPTION")
	if card.description == "no lleva descripcion" or (card.description and card.description:match(" description$")) then
		card.description = nil
	end
	local a = list[1]
	if a and not e.user_selection and t.type ~= "pixie" then
		card.attack = attack(db, a, nil, false, a.bullets and a.bullets[1])
		if a.bullets then
			if a.cooldowns then
				card.short_range = e.attacks.short_range
				card.attack.cooldown_sec = a.cooldowns[1]
				card.long_shot = attack(db, a, nil, false, a.bullets[2])
				card.long_shot.cooldown_sec = a.cooldowns[2]
				card.attack.critical_chance, card.long_shot.critical_chance = unpack(a.critical_chances)
			else
				card.additional_shots = {}
				for i = 2, #a.bullets do card.additional_shots[i-1] = attack(db, a, nil, false, a.bullets[i]) end
			end
		end
	end
	for _, item in ipairs(items) do
		local key = item.action_arg
		if item.action == "tw_buy_soldier" then
			local soldier = db[key]
			local hire = unit(db, soldier)
			hire.price = soldier.unit.price
			hire.total_at_capacity = (repair or 0) + hire.price * b.max_soldiers
			card.hires = card.hires or {}
			card.hires[#card.hires+1] = hire
			card.auto_replenish, card.capacity = false, b.max_soldiers
		elseif item.action == "tw_buy_attack" then
			local index = tonumber(key)
			local shot = list[index]
			local paid = attack(db, shot)
			paid.price, paid.shots, paid.index = shot.price, shot.shots, index
			if t.type == "baby_black_dragon" then
				local dragon = db.decal_black_baby_dragon
				paid.area = effect(db, dragon.attacks.list[1].aura)
			end
			card.paid_attacks = card.paid_attacks or {}
			card.paid_attacks[#card.paid_attacks+1] = paid
		elseif item.action == "tw_point" then
			card.point_attack = true
		elseif item.action == "upgrade_power" and e.powers and e.powers[key] then
			card.powers = card.powers or {}
			card.powers[key] = power_card(db, e, s, key, e.powers[key], msg)
		end
	end
	if s and not card.hires and not (e.attacks and e.powers and (e.powers.elemental or e.powers.rider or e.powers.nature or e.powers.frankie)) then
		card.unit, card.capacity, card.auto_replenish = unit(db, s), b.max_soldiers, true
		card.respawn_sec = s.health and s.health.dead_lifetime
		if s.attacks then
			card.capacity, card.attack, card.auto_replenish = 1, card.unit.ranged, nil
		end
	end
	return card
end

-- Enemies are already ordered by distance in path nodes, then ID. Validate
-- the exact coordinates we return against both native selections. KR1's
-- click callback filters targets more strictly than the firing coroutine.
local MAX_AIM_POINTS = 5
local function aim_points(tower, store, enemies)
	local us = tower.user_selection
	local U = require("utils")
	local points = {}
	local function enemy(e) return e.enemy end
	for _, row in ipairs(enemies) do
		local e = store.entities[row.id]
		local rect = e.ui and e.ui.click_rect
		if e.pos and rect and e.ui.can_click then
			local x = e.pos.x + rect.pos.x + rect.size.x / 2
			local y = e.pos.y + rect.pos.y + rect.size.y / 2
			if us.can_select_point_fn(tower, x, y, store) == e
				and U.find_entity_at_pos(store.entities, x, y, enemy) == e then
				points[#points+1] = {id=e.id, x=x, y=y}
				if #points == MAX_AIM_POINTS then break end
			end
		end
	end
	return points
end

-- Reuse collect_paths' active flag and final node, including portal cutoffs.
-- Only the first hit matters. Parallel tracks stay in the native path database.
local function partial_paths(paths, tower, source)
	if not paths or #paths == 0 or tower.blocked or tower.constructing or tower.manual_target
		or source.is_holder or source.manual_target or source.blocked or source.constructing then return end
	local center = source.fire_origin
	local radius = center and center.range or source.attack_range or source.range
	if not radius or radius <= 0 then return end
	if not center then
		if not tower.pos then return end
		local offset = source.range_offset or tower.range_offset or {}
		center = {x=tower.pos.x + (offset.x or 0), y=tower.pos.y + (offset.y or 0)}
	end
	local native = require("path_db").paths
	local inside = require("utils").is_inside_ellipse
	local function hits(nodes, last)
		for ni = 1, math.min(last, #nodes) do
			if inside(nodes[ni], center, radius) then return true end
		end
		return false
	end
	local partial
	for _, path in ipairs(paths) do
		local tracks = native[path.path_index]
		if path.active and path.node_count > 0 and hits(tracks[1], path.node_count) then
			for si, nodes in pairs(tracks) do
				if type(si) == "number" and si > 1 and #nodes > 0 and not hits(nodes, path.node_count) then
					partial = partial or {}
					partial[#partial+1] = path.path_index
					break
				end
			end
		end
	end
	return partial
end

function Cards.reader(E, menus, msg, holder_id, store, enemies, paths)
	local db = E.entities
	-- Once repaired the original holder is gone. Recover the nominal cost
	-- from its menu edge, without counting later purchases in tower.spent.
	local repair_costs = {}
	for _, holder in pairs(db) do
		if holder.tower_holder and holder.tower and holder.tower.type ~= "holder" then
			local t = holder.tower
			for _, item in ipairs((menus[t.type] or {})[t.level] or {}) do
				local target = db[item.action_arg]
				if item.action == "tw_upgrade" and target and target.tower then
					repair_costs[item.action_arg] = target.tower.price
				end
			end
		end
	end
	return function(tower, e)
		if holder_id ~= nil and tostring(tower.holder_id) ~= tostring(holder_id)
			and tostring(tower.id) ~= tostring(holder_id) then return end
		if not tower.is_holder and not tower.constructing then
			tower.card = describe(db, menus, msg, e, repair_costs[e.template_name])
			tower.partial_paths = partial_paths(paths, tower, tower)
			if tower.manual_target == "enemy" then
				tower.card.range = nil  -- Manual ray range lives on powers.ray.stats.
				for _, option in ipairs(tower.special_options) do
					if option.action == "point_tower" and option.ready then
						tower.aim_points = aim_points(e, store, enemies)
					end
				end
			end
		end
		-- Reuse the filtered options. Never enumerate locked branches.
		for _, options in ipairs({tower.build_options, tower.upgrade_options}) do
			for _, opt in ipairs(options) do
				local target = db[opt.target_template]
				if target and target.tower then
					opt.card = describe(db, menus, msg, target, tower.special_holder and opt.price or nil)
					-- A built tower can have a different firing center from its holder.
					local src, dst = tower.range_offset or {}, target.tower.range_offset or {}
					if (opt.range or opt.rally_range) and ((src.x or 0) ~= (dst.x or 0) or (src.y or 0) ~= (dst.y or 0)) then
						opt.range_offset = { x=dst.x or 0, y=dst.y or 0 }
					end
					opt.partial_paths = partial_paths(paths, tower, opt)
				end
			end
		end
		if tower.special_holder and e.unfreeze_upgrade_to then
			local target = db[e.unfreeze_upgrade_to]
			tower.card = describe(db, menus, msg, target, target.tower.price)
			tower.card.activation = "fireball"
		end
	end
end

return Cards
