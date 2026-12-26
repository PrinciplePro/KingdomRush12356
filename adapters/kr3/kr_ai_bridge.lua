-- adapters/kr3/kr_ai_bridge.lua
-- Phase 1A: Read-only tactical state + safe pause/auto-pause NDJSON bridge for KR3 (Kingdom Rush Origins).
-- Loaded natively via `-custom_script kr_ai_bridge` + LUA_PATH without modifying the game install directory.

local socket = require("socket")
local json = require("json")
local bit = require("bit")

local BRIDGE_HOST = "127.0.0.1"
local BRIDGE_PORT = 18770
local BRIDGE_VERSION = "0.1.0-phase1a"
local MAX_LINE_BYTES = 65536
local MAX_CLIENTS = 4
local MAX_COMMANDS_PER_FRAME = 16

local M = {
	host = BRIDGE_HOST,
	port = BRIDGE_PORT,
	version = BRIDGE_VERSION,
	server = nil,
	clients = {},
	initialized = false,
	last_error = nil,
	auto_pause = {
		enabled = false,
		wave_start = true,
		new_enemy_type = true,
		leak_danger = true,
		leak_danger_nodes = 12,
		max_run_seconds = 0, -- 0 disables timer-based auto-pause
	},
	tracker = {
		battle_key = nil,
		last_wave_number = 0,
		seen_enemy_types = {},
		leak_alerted_ids = {},
		run_start_tick_ts = nil,
		was_paused = true,
		last_auto_pause = nil,
	},
}

-- Safe lazy module loader (avoids failing before engine finishes setting package.path)
local function safe_require(mod_name)
	local ok, mod = pcall(require, mod_name)
	if ok then
		return mod
	end
	return nil
end

local function finite_num(v)
	if type(v) ~= "number" then
		return nil
	end
	if v ~= v or v == math.huge or v == -math.huge then
		return nil
	end
	return v
end

local function round2(v)
	local n = finite_num(v)
	if not n then
		return nil
	end
	return math.floor(n * 100 + 0.5) / 100
end

local function list_contains(list, target)
	if type(list) ~= "table" then
		return false
	end
	for _, v in ipairs(list) do
		if v == target then
			return true
		end
	end
	for _, v in pairs(list) do
		if v == target then
			return true
		end
	end
	return false
end

local function log_msg(level, fmt, ...)
	local ok_fmt, msg = pcall(string.format, fmt, ...)
	if not ok_fmt then
		msg = tostring(fmt)
	end
	local log_mod = safe_require("klua.log")
	if log_mod and type(log_mod[level]) == "function" then
		pcall(log_mod[level], "[kr_ai_bridge] " .. msg)
	else
		print("[kr_ai_bridge][" .. tostring(level) .. "] " .. msg)
	end
end

local function get_active_slot_idx()
	local storage = safe_require("storage")
	if type(storage) == "table" and storage.active_slot_idx ~= nil then
		return storage.active_slot_idx
	end
	return nil
end

local function get_screen_name()
	local dir = rawget(_G, "director")
	if type(dir) ~= "table" then
		local main_tbl = rawget(_G, "main")
		if type(main_tbl) == "table" then
			dir = main_tbl.handler
		end
	end
	if type(dir) == "table" and type(dir.active_item) == "table" then
		if type(dir.active_item.item_name) == "string" then
			return dir.active_item.item_name
		end
	end
	return "unknown"
end

local function get_live_game()
	local dir = rawget(_G, "director")
	local g = rawget(_G, "game")
	if type(dir) == "table" and type(g) == "table" and dir.active_item == g and type(g.store) == "table" then
		return g
	end
	return nil
end

local function is_in_active_battle(g)
	if not g or type(g.store) ~= "table" then
		return false
	end
	return g.store.game_outcome == nil
end

local function is_pause_menu_open(g)
	if not g or type(g.game_gui) ~= "table" then
		return false
	end
	local pv = g.game_gui.pauseview
	if type(pv) == "table" then
		return pv.hidden == false
	end
	return false
end

-- Hard redline guard for all future gameplay write / restart operations (Phase 1B+)
function M.assert_write_allowed()
	local slot_idx = get_active_slot_idx()
	if slot_idx == 1 then
		return false, "SLOT_1_PROTECTED", "Write blocked: active_slot_idx == 1 (user main save is protected; switch to Slot 3)"
	end
	if slot_idx == nil then
		return false, "NO_ACTIVE_SLOT", "Write blocked: active_slot_idx is nil (select disposable Slot 3 first)"
	end
	local g = get_live_game()
	if not is_in_active_battle(g) then
		return false, "NOT_IN_BATTLE", "Write blocked: no active battle running"
	end
	return true, nil, nil
end

function M.reset_tracker(reason)
	M.tracker.battle_key = nil
	M.tracker.last_wave_number = 0
	M.tracker.seen_enemy_types = {}
	M.tracker.leak_alerted_ids = {}
	M.tracker.run_start_tick_ts = nil
	M.tracker.was_paused = true
	M.tracker.last_auto_pause = nil
	if reason then
		log_msg("info", "Tracker reset (%s)", tostring(reason))
	end
end

local function make_battle_key(store)
	return string.format(
		"%s:%s:%s:%s",
		tostring(store.level_idx),
		tostring(store.level_mode),
		tostring(store.level_difficulty),
		tostring(store.restarted or store.restart_count or 0)
	)
end

local function sync_battle_tracker(g)
	if not is_in_active_battle(g) then
		if M.tracker.battle_key ~= nil then
			M.reset_tracker("left_battle")
		end
		return
	end
	local store = g.store
	local key = make_battle_key(store)
	if M.tracker.battle_key ~= key then
		M.reset_tracker("battle_changed")
		M.tracker.battle_key = key
		M.tracker.last_wave_number = store.wave_group_number or 0
		M.tracker.run_start_tick_ts = finite_num(store.tick_ts) or 0
		M.tracker.was_paused = (store.paused == true)
	end
end

local function resolve_upgrade_price(entity_db, template_name)
	if not entity_db or type(entity_db.get_template) ~= "function" then
		return nil
	end
	local ok, tpl = pcall(entity_db.get_template, entity_db, template_name)
	if not ok or type(tpl) ~= "table" then
		return nil
	end
	if tpl.build_name then
		local ok2, built = pcall(entity_db.get_template, entity_db, tpl.build_name)
		if ok2 and type(built) == "table" and type(built.tower) == "table" then
			return finite_num(built.tower.price), tpl.build_name
		end
	end
	if type(tpl.tower) == "table" then
		return finite_num(tpl.tower.price), template_name
	end
	return nil, template_name
end

local function collect_towers(store)
	local tower_menus = safe_require("data.tower_menus_data")
	local entity_db = safe_require("entity_db")
	local locked_towers = store.locked_towers or {}
	local gold = finite_num(store.player_gold) or 0
	local towers = {}

	if type(store.entities) ~= "table" then
		return towers
	end

	for _, e in pairs(store.entities) do
		if type(e) == "table" and type(e.tower) == "table" then
			local t = e.tower
			local is_holder = (e.tower_holder ~= nil)
			local build_options = {}
			local upgrade_options = {}
			local power_options = {}
			local can_rally = false

			if type(tower_menus) == "table" and t.type ~= nil and t.level ~= nil then
				local by_type = tower_menus[t.type]
				local menu_items = (type(by_type) == "table") and by_type[t.level] or nil
				if type(menu_items) == "table" then
					for _, item in ipairs(menu_items) do
						if type(item) == "table" then
							local act = item.action
							local arg = item.action_arg
							if act == "tw_upgrade" and type(arg) == "string" then
								local is_locked = list_contains(locked_towers, arg)
								local price, target_name = resolve_upgrade_price(entity_db, arg)
								if not is_locked and target_name and target_name ~= arg then
									is_locked = list_contains(locked_towers, target_name)
								end
								if not is_locked then
									local opt = {
										action = act,
										template = arg,
										target_template = target_name or arg,
										price = price,
										affordable = (price ~= nil and gold >= price) or false,
										place = item.place,
									}
									if is_holder then
										table.insert(build_options, opt)
									else
										table.insert(upgrade_options, opt)
									end
								end
							elseif act == "tw_unblock" and type(arg) == "string" and e.tower_holder then
								local price = finite_num(e.tower_holder.unblock_price)
								table.insert(upgrade_options, {
									action = act,
									template = arg,
									target_template = arg,
									price = price,
									affordable = (price ~= nil and gold >= price) or false,
									place = item.place,
								})
							elseif act == "upgrade_power" and type(arg) == "string" and type(e.powers) == "table" then
								local p = e.powers[arg]
								if type(p) == "table" then
									local lvl = finite_num(p.level) or 0
									local max_lvl = finite_num(p.max_level) or 0
									local maxed = (lvl >= max_lvl)
									local price = nil
									if not maxed then
										price = (lvl == 0) and finite_num(p.price_base) or finite_num(p.price_inc)
									end
									table.insert(power_options, {
										action = act,
										power = arg,
										level = lvl,
										max_level = max_lvl,
										maxed = maxed,
										price = price,
										affordable = (not maxed and price ~= nil and gold >= price) or false,
										place = item.place,
									})
								end
							elseif act == "tw_rally" then
								can_rally = true
							end
						end
					end
				end
			end

			local rally_pos = nil
			if type(e.barrack) == "table" and type(e.barrack.rally_pos) == "table" then
				rally_pos = { x = round2(e.barrack.rally_pos.x), y = round2(e.barrack.rally_pos.y) }
			elseif type(t.default_rally_pos) == "table" then
				rally_pos = { x = round2(t.default_rally_pos.x), y = round2(t.default_rally_pos.y) }
			end

			local tower_entry = {
				id = e.id,
				holder_id = t.holder_id,
				template_name = e.template_name,
				type = t.type,
				level = finite_num(t.level),
				is_holder = is_holder,
				blocked = (is_holder and e.tower_holder.blocked == true) or false,
				pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil,
				spent = finite_num(t.spent) or 0,
				can_be_sold = (t.can_be_sold == true),
				can_rally = can_rally or (e.barrack ~= nil),
				rally_pos = rally_pos,
				build_options = build_options,
				upgrade_options = upgrade_options,
				power_options = power_options,
			}
			table.insert(towers, tower_entry)
		end
	end

	table.sort(towers, function(a, b)
		return (tonumber(a.holder_id) or tonumber(a.id) or 0) < (tonumber(b.holder_id) or tonumber(b.id) or 0)
	end)
	return towers
end

local function collect_heroes(g)
	local store = g.store
	local hero_entities = {}
	local seen = {}

	if type(g.game_gui) == "table" and type(g.game_gui.list_heroes) == "function" then
		local ok, list = pcall(g.game_gui.list_heroes, g.game_gui)
		if ok and type(list) == "table" then
			for _, h in ipairs(list) do
				if type(h) == "table" and h.id ~= nil and not seen[h.id] then
					seen[h.id] = true
					table.insert(hero_entities, h)
				end
			end
		end
	end

	if #hero_entities == 0 and type(store.entities) == "table" then
		for _, e in pairs(store.entities) do
			if type(e) == "table" and e.hero ~= nil and e.id ~= nil and not seen[e.id] then
				seen[e.id] = true
				table.insert(hero_entities, e)
			end
		end
	end

	local heroes = {}
	for _, h in ipairs(hero_entities) do
		local skills = {}
		if type(h.hero) == "table" and type(h.hero.skills) == "table" then
			for sname, sdata in pairs(h.hero.skills) do
				if type(sdata) == "table" then
					table.insert(skills, {
						name = tostring(sname),
						level = finite_num(sdata.level) or 0,
					})
				end
			end
			table.sort(skills, function(a, b)
				return a.name < b.name
			end)
		end

		local rally_pos = nil
		if type(h.nav_rally) == "table" and type(h.nav_rally.pos) == "table" then
			rally_pos = { x = round2(h.nav_rally.pos.x), y = round2(h.nav_rally.pos.y) }
		end

		table.insert(heroes, {
			id = h.id,
			template_name = h.template_name,
			pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
			hp = type(h.health) == "table" and finite_num(h.health.hp) or nil,
			hp_max = type(h.health) == "table" and finite_num(h.health.hp_max) or nil,
			dead = (type(h.health) == "table" and h.health.dead == true) or false,
			level = type(h.hero) == "table" and finite_num(h.hero.level) or nil,
			xp = type(h.hero) == "table" and finite_num(h.hero.xp) or nil,
			rally_pos = rally_pos,
			skills = skills,
		})
	end
	return heroes
end

local function collect_abilities(g)
	local abilities = {}
	if type(g.game_gui) ~= "table" then
		return abilities
	end
	local store = g.store
	local now_ts = finite_num(store.ts) or finite_num(store.tick_ts) or 0
	local specs = {
		{ slot = 1, key = "power_1", id = "power_1", kind = "spell" },
		{ slot = 2, key = "power_2", id = "power_2", kind = "reinforcements" },
		{ slot = 3, key = "power_3", id = "power_3", kind = "hero_ultimate" },
	}
	for _, spec in ipairs(specs) do
		local btn = g.game_gui[spec.key]
		if type(btn) == "table" then
			local mode = tostring(btn.mode or "unknown")
			local disabled = false
			if type(btn.is_disabled) == "function" then
				local ok, res = pcall(btn.is_disabled, btn)
				if ok then
					disabled = (res == true)
				end
			end
			local cd_total = finite_num(btn.cooldown_time) or 0
			local cd_rem = 0
			if mode == "cooldown" and btn.start_ts ~= nil then
				cd_rem = math.max(0, cd_total - (now_ts - (finite_num(btn.start_ts) or 0)))
			elseif mode == "locked" then
				cd_rem = nil
			end
			local ready = (not disabled) and (mode == "default" or mode == "ready" or mode == "selected" or mode == "highlighted")
			table.insert(abilities, {
				slot = spec.slot,
				id = spec.id,
				kind = spec.kind,
				mode = mode,
				ready = ready,
				disabled = disabled,
				cooldown_remaining = cd_rem ~= nil and round2(cd_rem) or nil,
				cooldown_total = round2(cd_total),
			})
		end
	end
	return abilities
end

local function compute_enemy_progress(path_db, nav_path)
	if not path_db or type(nav_path) ~= "table" or nav_path.pi == nil then
		return nil, nil
	end
	local to_goal = nil
	local from_start = nil
	if type(path_db.nodes_to_goal) == "function" then
		local ok, v = pcall(path_db.nodes_to_goal, path_db, nav_path)
		if ok then
			to_goal = finite_num(v)
		end
	end
	if type(path_db.nodes_from_start) == "function" then
		local ok, v = pcall(path_db.nodes_from_start, path_db, nav_path)
		if ok then
			from_start = finite_num(v)
		end
	end
	local progress = nil
	if to_goal ~= nil and from_start ~= nil and (to_goal + from_start) > 0 then
		progress = round2(from_start / (to_goal + from_start))
	end
	return to_goal, progress
end

local function collect_enemies(store)
	local path_db = safe_require("path_db")
	local f_flying = rawget(_G, "F_FLYING")
	local enemies = {}

	if type(store.entities) ~= "table" then
		return enemies
	end

	for _, e in pairs(store.entities) do
		if type(e) == "table" and e.enemy ~= nil then
			local dead = (type(e.health) == "table" and e.health.dead == true)
			if not dead then
				local to_goal, progress = compute_enemy_progress(path_db, e.nav_path)
				local flying = false
				if f_flying and type(e.vis) == "table" and type(e.vis.flags) == "number" then
					flying = (bit.band(e.vis.flags, f_flying) ~= 0)
				end
				table.insert(enemies, {
					id = e.id,
					template_name = e.template_name,
					pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil,
					hp = type(e.health) == "table" and round2(e.health.hp) or nil,
					hp_max = type(e.health) == "table" and round2(e.health.hp_max) or nil,
					armor = type(e.health) == "table" and round2(e.health.armor) or 0,
					magic_armor = type(e.health) == "table" and round2(e.health.magic_armor) or 0,
					flying = flying,
					speed = type(e.motion) == "table" and round2(e.motion.max_speed) or nil,
					path_index = type(e.nav_path) == "table" and e.nav_path.pi or nil,
					subpath_index = type(e.nav_path) == "table" and e.nav_path.spi or nil,
					node_index = type(e.nav_path) == "table" and e.nav_path.ni or nil,
					nodes_to_goal = to_goal,
					progress = progress,
				})
			end
		end
	end

	table.sort(enemies, function(a, b)
		local ag = a.nodes_to_goal or 1e9
		local bg = b.nodes_to_goal or 1e9
		if ag ~= bg then
			return ag < bg
		end
		return (tonumber(a.id) or 0) < (tonumber(b.id) or 0)
	end)
	return enemies
end

local function collect_paths()
	local path_db = safe_require("path_db")
	local paths = {}
	if type(path_db) ~= "table" or type(path_db.paths) ~= "table" then
		return paths
	end
	for pi, subpaths in ipairs(path_db.paths) do
		local active = true
		if type(path_db.is_path_active) == "function" then
			local ok, v = pcall(path_db.is_path_active, path_db, pi)
			if ok then
				active = (v == true)
			end
		end
		local main_nodes = type(subpaths) == "table" and subpaths[1] or nil
		local node_count = type(main_nodes) == "table" and #main_nodes or 0
		local waypoints = {}
		if node_count > 0 then
			local step = math.max(1, math.floor(node_count / 10))
			for ni = 1, node_count, step do
				local pt = main_nodes[ni]
				if type(pt) == "table" then
					table.insert(waypoints, { ni = ni, x = round2(pt.x), y = round2(pt.y) })
				end
			end
			if waypoints[#waypoints] == nil or waypoints[#waypoints].ni ~= node_count then
				local last_pt = main_nodes[node_count]
				if type(last_pt) == "table" then
					table.insert(waypoints, { ni = node_count, x = round2(last_pt.x), y = round2(last_pt.y) })
				end
			end
		end
		table.insert(paths, {
			path_index = pi,
			active = active,
			node_count = node_count,
			waypoints = waypoints,
		})
	end
	return paths
end

local function collect_waves_peek(store)
	local wave_db = safe_require("wave_db")
	if type(wave_db) ~= "table" or type(wave_db.groups_count) ~= "function" then
		return nil
	end
	local ok_cnt, total = pcall(wave_db.groups_count, wave_db)
	if not ok_cnt or type(total) ~= "number" then
		return nil
	end
	local groups = {}
	local cap = math.min(total, 50)
	for i = 1, cap do
		local ok_g, grp = pcall(wave_db.get_group, wave_db, i)
		if ok_g and type(grp) == "table" then
			local spawns_summary = {}
			if type(grp.waves) == "table" then
				for _, w in ipairs(grp.waves) do
					if type(w) == "table" and type(w.spawns) == "table" then
						for _, sp in ipairs(w.spawns) do
							if type(sp) == "table" and sp.creep then
								table.insert(spawns_summary, {
									creep = sp.creep,
									count = finite_num(sp.max) or 0,
									path_index = w.path_index or sp.path,
								})
							end
						end
					end
				end
			end
			table.insert(groups, {
				wave_number = i,
				interval = finite_num(grp.interval),
				spawns = spawns_summary,
			})
		end
	end
	return {
		current_wave = store.wave_group_number,
		total_waves = total,
		groups = groups,
	}
end

local function evaluate_auto_pause(g)
	if not M.auto_pause.enabled then
		return
	end
	if not is_in_active_battle(g) then
		return
	end
	local store = g.store
	local paused = (store.paused == true)

	if paused then
		M.tracker.was_paused = true
		return
	end

	local now_tick_ts = finite_num(store.tick_ts) or 0
	if M.tracker.was_paused or M.tracker.run_start_tick_ts == nil then
		M.tracker.run_start_tick_ts = now_tick_ts
		M.tracker.was_paused = false
	end

	local trigger_reason = nil
	local trigger_detail = nil

	-- 1. wave_start
	local cur_wave = finite_num(store.wave_group_number) or 0
	if cur_wave > (M.tracker.last_wave_number or 0) then
		M.tracker.last_wave_number = cur_wave
		if M.auto_pause.wave_start then
			trigger_reason = "wave_start"
			trigger_detail = { wave = cur_wave }
		end
	end

	-- 2 & 3. new_enemy_type & leak_danger
	if not trigger_reason and (M.auto_pause.new_enemy_type or M.auto_pause.leak_danger) and type(store.entities) == "table" then
		local path_db = safe_require("path_db")
		local danger_nodes = finite_num(M.auto_pause.leak_danger_nodes) or 12
		for _, e in pairs(store.entities) do
			if type(e) == "table" and e.enemy ~= nil then
				local dead = (type(e.health) == "table" and e.health.dead == true)
				if not dead then
					local tname = e.template_name
					if M.auto_pause.new_enemy_type and type(tname) == "string" and not M.tracker.seen_enemy_types[tname] then
						M.tracker.seen_enemy_types[tname] = true
						if not trigger_reason then
							trigger_reason = "new_enemy_type"
							trigger_detail = { template_name = tname, enemy_id = e.id }
						end
					elseif type(tname) == "string" then
						M.tracker.seen_enemy_types[tname] = true
					end

					if not trigger_reason and M.auto_pause.leak_danger and e.id ~= nil and not M.tracker.leak_alerted_ids[e.id] then
						local to_goal = compute_enemy_progress(path_db, e.nav_path)
						if to_goal ~= nil and to_goal <= danger_nodes then
							M.tracker.leak_alerted_ids[e.id] = true
							trigger_reason = "leak_danger"
							trigger_detail = {
								enemy_id = e.id,
								template_name = tname,
								nodes_to_goal = to_goal,
							}
						end
					end
				end
			end
		end
	end

	-- 4. max_run_seconds (simulation clock tick_ts)
	local max_run = finite_num(M.auto_pause.max_run_seconds) or 0
	if not trigger_reason and max_run > 0 then
		local elapsed = now_tick_ts - (M.tracker.run_start_tick_ts or now_tick_ts)
		if elapsed >= max_run then
			trigger_reason = "max_run_seconds"
			trigger_detail = { elapsed_sim_seconds = round2(elapsed), limit = max_run }
		end
	end

	if trigger_reason then
		store.paused = true
		M.tracker.was_paused = true
		M.tracker.last_auto_pause = {
			reason = trigger_reason,
			detail = trigger_detail,
			tick = finite_num(store.tick) or 0,
			tick_ts = round2(now_tick_ts),
			wave = cur_wave,
		}
		log_msg("info", "Auto-paused: %s at tick=%s", trigger_reason, tostring(store.tick))
	end
end

local function handle_ping()
	local ver = rawget(_G, "version")
	local slot_idx = get_active_slot_idx()
	return {
		ok = true,
		data = {
			game = rawget(_G, "KR_GAME") or "kr3",
			version = (type(ver) == "table" and ver.string) or "unknown",
			bridge_version = M.version,
			host = M.host,
			port = M.port,
			screen = get_screen_name(),
			active_slot_idx = slot_idx,
			slot_1_protected = (slot_idx == 1),
		},
	}
end

local function handle_get_state(params)
	params = type(params) == "table" and params or {}
	local allow_wave_peek = (params.allow_wave_peek == true)
	local g = get_live_game()
	sync_battle_tracker(g)

	local slot_idx = get_active_slot_idx()
	local in_battle = is_in_active_battle(g)
	local data = {
		game = rawget(_G, "KR_GAME") or "kr3",
		screen = get_screen_name(),
		in_battle = in_battle,
		active_slot_idx = slot_idx,
		slot_1_protected = (slot_idx == 1),
		paused = (g and type(g.store) == "table" and g.store.paused == true) or false,
		pause_menu_open = is_pause_menu_open(g),
		last_auto_pause = M.tracker.last_auto_pause,
		auto_pause_config = {
			enabled = M.auto_pause.enabled,
			wave_start = M.auto_pause.wave_start,
			new_enemy_type = M.auto_pause.new_enemy_type,
			leak_danger = M.auto_pause.leak_danger,
			leak_danger_nodes = M.auto_pause.leak_danger_nodes,
			max_run_seconds = M.auto_pause.max_run_seconds,
		},
	}

	if g and type(g.store) == "table" then
		local store = g.store
		data.battle = {
			level_idx = store.level_idx,
			level_mode = store.level_mode,
			level_difficulty = store.level_difficulty,
			wave_group_number = finite_num(store.wave_group_number) or 0,
			wave_group_total = finite_num(store.wave_group_total) or 0,
			waves_finished = (store.waves_finished == true),
			next_wave_group_ready = (store.next_wave_group_ready == true),
			lives = finite_num(store.lives) or 0,
			gold = finite_num(store.player_gold) or 0,
			score = finite_num(store.player_score) or 0,
			tick = finite_num(store.tick) or 0,
			tick_ts = round2(store.tick_ts) or 0,
			tick_length = finite_num(store.tick_length),
			game_outcome = store.game_outcome,
		}
		data.towers = collect_towers(store)
		data.heroes = collect_heroes(g)
		data.abilities = collect_abilities(g)
		data.enemies = collect_enemies(store)
		data.paths = collect_paths()
		if allow_wave_peek then
			data.waves_peek = collect_waves_peek(store)
		end
	end

	return { ok = true, data = data }
end

local function handle_set_paused(params)
	params = type(params) == "table" and params or {}
	if type(params.paused) ~= "boolean" then
		return {
			ok = false,
			error = { code = "INVALID_PARAMS", message = "Field 'paused' must be a boolean" },
		}
	end
	local g = get_live_game()
	if not is_in_active_battle(g) then
		return {
			ok = false,
			error = { code = "NOT_IN_BATTLE", message = "Cannot change pause state outside an active battle" },
		}
	end
	local pause_menu_open = is_pause_menu_open(g)
	if (not params.paused) and pause_menu_open then
		return {
			ok = false,
			error = {
				code = "PAUSE_MENU_OPEN",
				message = "Cannot unpause while native ESC pause menu is open",
			},
		}
	end

	local store = g.store
	store.paused = params.paused
	if not params.paused then
		M.tracker.run_start_tick_ts = finite_num(store.tick_ts) or 0
		M.tracker.was_paused = false
	else
		M.tracker.was_paused = true
	end

	return {
		ok = true,
		data = {
			paused = (store.paused == true),
			pause_menu_open = pause_menu_open,
			tick = finite_num(store.tick) or 0,
			tick_ts = round2(store.tick_ts) or 0,
		},
	}
end

local function handle_configure_auto_pause(params)
	if type(params) ~= "table" then
		return {
			ok = false,
			error = { code = "INVALID_PARAMS", message = "Params must be a JSON object" },
		}
	end
	local bool_fields = { "enabled", "wave_start", "new_enemy_type", "leak_danger" }
	for _, k in ipairs(bool_fields) do
		if params[k] ~= nil then
			if type(params[k]) ~= "boolean" then
				return {
					ok = false,
					error = { code = "INVALID_PARAMS", message = "Field '" .. k .. "' must be a boolean" },
				}
			end
			M.auto_pause[k] = params[k]
		end
	end
	if params.leak_danger_nodes ~= nil then
		local v = finite_num(params.leak_danger_nodes)
		if not v or v < 0 then
			return {
				ok = false,
				error = { code = "INVALID_PARAMS", message = "Field 'leak_danger_nodes' must be a non-negative number" },
			}
		end
		M.auto_pause.leak_danger_nodes = v
	end
	if params.max_run_seconds ~= nil then
		local v = finite_num(params.max_run_seconds)
		if not v or v < 0 then
			return {
				ok = false,
				error = { code = "INVALID_PARAMS", message = "Field 'max_run_seconds' must be a non-negative number" },
			}
		end
		M.auto_pause.max_run_seconds = v
	end
	if params.clear_last == true then
		M.tracker.last_auto_pause = nil
	end

	local g = get_live_game()
	sync_battle_tracker(g)
	if is_in_active_battle(g) and not g.store.paused then
		M.tracker.run_start_tick_ts = finite_num(g.store.tick_ts) or 0
		M.tracker.was_paused = false
	end

	return {
		ok = true,
		data = {
			auto_pause_config = {
				enabled = M.auto_pause.enabled,
				wave_start = M.auto_pause.wave_start,
				new_enemy_type = M.auto_pause.new_enemy_type,
				leak_danger = M.auto_pause.leak_danger,
				leak_danger_nodes = M.auto_pause.leak_danger_nodes,
				max_run_seconds = M.auto_pause.max_run_seconds,
			},
		},
	}
end

local COMMANDS = {
	ping = handle_ping,
	get_state = handle_get_state,
	set_paused = handle_set_paused,
	configure_auto_pause = handle_configure_auto_pause,
}

function M.dispatch_request(req)
	if type(req) ~= "table" or type(req.cmd) ~= "string" then
		return {
			ok = false,
			id = (type(req) == "table" and req.id) or nil,
			error = { code = "INVALID_REQUEST", message = "Request must be an object with string field 'cmd'" },
		}
	end
	local handler = COMMANDS[req.cmd]
	if not handler then
		return {
			ok = false,
			id = req.id,
			error = { code = "UNKNOWN_COMMAND", message = "Unsupported command: " .. tostring(req.cmd) },
		}
	end
	local ok, resp = pcall(handler, req.params)
	if not ok then
		return {
			ok = false,
			id = req.id,
			error = { code = "INTERNAL_ERROR", message = tostring(resp) },
		}
	end
	resp.id = req.id
	return resp
end

function M.process_line(line)
	if #line > MAX_LINE_BYTES then
		return json.encode({
			ok = false,
			error = { code = "LINE_TOO_LONG", message = "Request exceeds max NDJSON line length" },
		}) .. "\n"
	end
	local ok_dec, req = pcall(json.decode, line)
	if not ok_dec then
		return json.encode({
			ok = false,
			error = { code = "MALFORMED_JSON", message = tostring(req) },
		}) .. "\n"
	end
	local resp = M.dispatch_request(req)
	local ok_enc, encoded = pcall(json.encode, resp)
	if not ok_enc then
		encoded = json.encode({
			ok = false,
			id = (type(req) == "table" and req.id) or nil,
			error = { code = "ENCODE_ERROR", message = tostring(encoded) },
		})
	end
	return encoded .. "\n"
end

local function close_client(idx)
	local c = M.clients[idx]
	if c and c.sock then
		pcall(c.sock.close, c.sock)
	end
	table.remove(M.clients, idx)
end

local function flush_client_out(c)
	while #c.out_buf > 0 do
		local sent, err, last = c.sock:send(c.out_buf)
		if sent then
			c.out_buf = string.sub(c.out_buf, sent + 1)
		elseif err == "timeout" then
			if last and last > 0 then
				c.out_buf = string.sub(c.out_buf, last + 1)
			end
			return true
		else
			return false
		end
	end
	return true
end

local function accept_clients()
	if not M.server then
		return
	end
	while #M.clients < MAX_CLIENTS do
		local client, err = M.server:accept()
		if not client then
			break
		end
		pcall(client.settimeout, client, 0)
		pcall(client.setoption, client, "tcp-nodelay", true)
		table.insert(M.clients, { sock = client, in_buf = "", out_buf = "" })
	end
end

local function poll_clients()
	local processed = 0
	for idx = #M.clients, 1, -1 do
		local c = M.clients[idx]
		local alive = true

		if #c.out_buf > 0 then
			alive = flush_client_out(c)
		end

		if alive then
			local chunk, err, partial = c.sock:receive(8192)
			local data = chunk or partial
			if data and #data > 0 then
				c.in_buf = c.in_buf .. data
				if #c.in_buf > MAX_LINE_BYTES * 2 then
					c.out_buf = c.out_buf .. json.encode({
						ok = false,
						error = { code = "BUFFER_OVERFLOW", message = "Input buffer exceeded limit" },
					}) .. "\n"
					flush_client_out(c)
					alive = false
				end
			end

			if alive then
				while processed < MAX_COMMANDS_PER_FRAME do
					local nl = string.find(c.in_buf, "\n", 1, true)
					if not nl then
						break
					end
					local line = string.sub(c.in_buf, 1, nl - 1)
					c.in_buf = string.sub(c.in_buf, nl + 1)
					if string.sub(line, -1) == "\r" then
						line = string.sub(line, 1, -2)
					end
					if #line > 0 then
						c.out_buf = c.out_buf .. M.process_line(line)
						processed = processed + 1
					end
				end
				if #c.out_buf > 0 then
					alive = flush_client_out(c)
				end
			end

			if err == "closed" then
				alive = false
			end
		end

		if not alive then
			close_client(idx)
		end
	end
end

function M:init()
	if self.initialized and self.server then
		return true
	end
	local srv, err = socket.tcp()
	if not srv then
		self.last_error = "socket.tcp failed: " .. tostring(err)
		log_msg("error", "%s", self.last_error)
		return false
	end
	local ok_opt, opt_err = srv:setoption("reuseaddr", true)
	if not ok_opt then
		log_msg("warning", "reuseaddr failed: %s", tostring(opt_err))
	end
	local ok_bind, bind_err = srv:bind(self.host, self.port)
	if not ok_bind then
		pcall(srv.close, srv)
		self.last_error = string.format("bind %s:%d failed: %s", self.host, self.port, tostring(bind_err))
		log_msg("error", "%s", self.last_error)
		return false
	end
	local ok_listen, listen_err = srv:listen(MAX_CLIENTS)
	if not ok_listen then
		pcall(srv.close, srv)
		self.last_error = "listen failed: " .. tostring(listen_err)
		log_msg("error", "%s", self.last_error)
		return false
	end
	srv:settimeout(0)
	self.server = srv
	self.initialized = true
	self.last_error = nil
	log_msg("info", "Listening on %s:%d (%s)", self.host, self.port, self.version)
	return true
end

function M:game_init()
	local ok, err = pcall(M.reset_tracker, "game_init")
	if not ok then
		log_msg("error", "game_init error: %s", tostring(err))
	end
end

function M:update(dt)
	local ok, err = pcall(function()
		if not self.initialized then
			self:init()
		end
		local g = get_live_game()
		sync_battle_tracker(g)
		evaluate_auto_pause(g)
		accept_clients()
		poll_clients()
	end)
	if not ok then
		self.last_error = tostring(err)
		log_msg("error", "update error: %s", self.last_error)
	end
end

-- Register native KR3 global hook expected by main.lua and all/game.lua
custom_script = M
return M
