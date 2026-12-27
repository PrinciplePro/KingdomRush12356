-- adapters/love2d_common/bridge_core.lua
-- Shared LÖVE 0.10.2 / LuaJIT 2.0.4 tactical bridge core for KR1, KR2 (Frontiers), and KR3 (Origins).
-- Provides non-blocking loopback TCP NDJSON server (127.0.0.1:18770), Slot 1 hard write-guard,
-- ring-buffer battle event_log, 7-trigger auto-pause, 9 native "front-door" write actions with
-- 2-tick paused settlement, notification dismissal, and deferred restart with socket keepalive.
-- Never writes to game install directories or game save files.

local socket = require("socket")
local json = require("json")
local bit = require("bit")

local BRIDGE_HOST = "127.0.0.1"
local BRIDGE_PORT = 18770
local BRIDGE_VERSION = "0.3.0-phase2"
local MAX_LINE_BYTES = 65536
local MAX_CLIENTS = 4
local MAX_COMMANDS_PER_FRAME = 16
local EVENT_LOG_CAPACITY = 256

local DEFAULT_ABILITY_SPECS = {
	{ slot = 1, key = "power_1", id = "power_1", kind = "spell" },
	{ slot = 2, key = "power_2", id = "power_2", kind = "reinforcements" },
}

local BridgeCore = {}

function BridgeCore.create(config)
	config = type(config) == "table" and config or {}
	local DEFAULT_GAME_ID = type(config.default_game_id) == "string" and config.default_game_id or "unknown"
	local ABILITY_SPECS = type(config.ability_specs) == "table" and config.ability_specs or DEFAULT_ABILITY_SPECS
	local VERSION = type(config.bridge_version) == "string" and config.bridge_version or BRIDGE_VERSION

	local M = {
		host = BRIDGE_HOST,
		port = BRIDGE_PORT,
		version = VERSION,
		default_game_id = DEFAULT_GAME_ID,
		ability_specs = ABILITY_SPECS,
		server = nil,
		clients = {},
		initialized = false,
		signals_registered = false,
		last_error = nil,
		pending_restart = false,
		auto_pause = {
			enabled = false,
			wave_start = true,
			new_enemy_type = true,
			leak_danger = true,
			leak_danger_nodes = 12,
			max_run_seconds = 0, -- 0 disables simulation-clock timer auto-pause
			gold_threshold = 0, -- 0 disables gold-threshold auto-pause
			hero_low_hp = 0, -- (0, 1) fraction (e.g. 0.35); 0 disables
			hero_died = true, -- triggers when any hero transitions alive -> dead
		},
		tracker = {
			battle_key = nil,
			last_wave_number = 0,
			last_lives = nil,
			last_outcome_reported = false,
			seen_enemy_types = {},
			leak_alerted_ids = {},
			hero_dead_state = {},
			hero_low_hp_alerted = {},
			gold_threshold_armed = true,
			run_start_tick_ts = nil,
			was_paused = true,
			last_auto_pause = nil,
		},
		event_log = {
			next_seq = 1,
			dropped = 0,
			items = {},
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

	local function make_vec(x, y)
		local V = safe_require("klua.vector")
		if type(V) == "table" and type(V.v) == "function" then
			return V.v(x, y)
		end
		return { x = x, y = y }
	end

	local function vec_dist(x1, y1, x2, y2)
		local dx = x1 - x2
		local dy = y1 - y2
		return math.sqrt(dx * dx + dy * dy)
	end

	local function err_resp(code, message, detail)
		local err = { code = code, message = message }
		if detail ~= nil then
			err.detail = detail
		end
		return { ok = false, error = err }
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

	local function emit_signal(name, ...)
		local sig = safe_require("hump.signal")
		if type(sig) == "table" and type(sig.emit) == "function" then
			pcall(sig.emit, name, ...)
		end
	end

	local function queue_sound(name)
		local S = safe_require("sound_db")
		if type(S) == "table" and type(S.queue) == "function" then
			pcall(S.queue, S, name)
		end
	end

	local function get_game_id()
		local gname = rawget(_G, "KR_GAME")
		if type(gname) == "string" and #gname > 0 then
			return gname
		end
		return DEFAULT_GAME_ID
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

	local function is_notification_open(g)
		if not g or type(g.game_gui) ~= "table" then
			return false
		end
		local nv = g.game_gui.notiview
		if type(nv) == "table" then
			return nv.hidden == false
		end
		return false
	end

	local function serialize_game_outcome(outcome)
		if outcome == nil then
			return nil
		end
		if type(outcome) == "table" then
			return {
				victory = (outcome.victory == true),
				stars = finite_num(outcome.stars) or 0,
				lives_left = finite_num(outcome.lives_left) or 0,
				level_idx = outcome.level_idx,
				level_mode = outcome.level_mode,
				level_difficulty = outcome.level_difficulty,
			}
		end
		return { raw = tostring(outcome) }
	end

	-- ============================================================
	-- In-Memory Event Ring Buffer (never touches game save files)
	-- ============================================================

	local function push_event(ev_type, payload, g)
		local store = (g and type(g.store) == "table") and g.store or nil
		local seq = M.event_log.next_seq
		M.event_log.next_seq = seq + 1

		local entry = {
			seq = seq,
			type = ev_type,
			tick = store and finite_num(store.tick) or 0,
			tick_ts = store and round2(store.tick_ts) or 0,
			wave = store and finite_num(store.wave_group_number) or 0,
			data = payload or {},
		}
		table.insert(M.event_log.items, entry)
		if #M.event_log.items > EVENT_LOG_CAPACITY then
			table.remove(M.event_log.items, 1)
			M.event_log.dropped = M.event_log.dropped + 1
		end
		return entry
	end

	local function clear_events()
		M.event_log.next_seq = 1
		M.event_log.dropped = 0
		M.event_log.items = {}
	end

	-- Hard redline guard for all gameplay write / restart operations.
	function M.assert_write_allowed(opts)
		opts = type(opts) == "table" and opts or {}
		local slot_idx = get_active_slot_idx()
		if slot_idx == 1 then
			return false, "SLOT_1_PROTECTED", "Write blocked: active_slot_idx == 1 (user main save is protected; switch to Slot 3)"
		end
		if slot_idx == nil then
			return false, "NO_ACTIVE_SLOT", "Write blocked: active_slot_idx is nil (select disposable Slot 3 first)"
		end
		local g = get_live_game()
		if not g then
			return false, "NOT_IN_BATTLE", "Write blocked: game screen is not active"
		end
		if (not opts.allow_outcome) and (not is_in_active_battle(g)) then
			return false, "NOT_IN_BATTLE", "Write blocked: no active battle running (game_outcome is set)"
		end
		if (not opts.allow_pause_menu) and is_pause_menu_open(g) then
			return false, "PAUSE_MENU_OPEN", "Write blocked: native ESC pause menu is open"
		end
		return true, nil, nil, g
	end

	function M.reset_tracker(reason)
		M.tracker.battle_key = nil
		M.tracker.last_wave_number = 0
		M.tracker.last_lives = nil
		M.tracker.last_outcome_reported = false
		M.tracker.seen_enemy_types = {}
		M.tracker.leak_alerted_ids = {}
		M.tracker.hero_dead_state = {}
		M.tracker.hero_low_hp_alerted = {}
		M.tracker.gold_threshold_armed = true
		M.tracker.run_start_tick_ts = nil
		M.tracker.was_paused = true
		M.tracker.last_auto_pause = nil
		clear_events()
		if reason then
			log_msg("info", "Tracker & event_log reset (%s)", tostring(reason))
		end
	end

	local function make_battle_key(store)
		return string.format(
			"%s:%s:%s:%s",
			tostring(store.level_idx),
			tostring(store.level_mode),
			tostring(store.level_difficulty),
			tostring(store.restart_count or store.restarted or 0)
		)
	end

	-- Runs up to max_ticks synchronous simulation ticks without toggling store.paused (so auto-pause never misfires).
	local function pulse_sim_ticks(g, max_ticks, done_fn)
		local sim = g.simulation
		local store = g.store
		if type(sim) ~= "table" or type(sim.do_tick) ~= "function" then
			return 0, (done_fn == nil) or (done_fn() == true)
		end
		local ticks = 0
		local dt = finite_num(store.tick_length) or (1 / 60)
		while ticks < max_ticks do
			if done_fn and done_fn() then
				return ticks, true
			end
			store.dt = dt
			store.ts = (finite_num(store.ts) or 0) + dt
			sim:do_tick()
			ticks = ticks + 1
			if done_fn and done_fn() then
				return ticks, true
			end
		end
		return ticks, (done_fn == nil) or (done_fn() == true)
	end

	local function resolve_upgrade_price(entity_db, template_name)
		if not entity_db or type(entity_db.get_template) ~= "function" then
			return nil, template_name
		end
		local ok, tpl = pcall(entity_db.get_template, entity_db, template_name)
		if not ok or type(tpl) ~= "table" then
			return nil, template_name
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

	local function is_tower_locked(store, template_name, target_name)
		if type(store) ~= "table" then
			return false
		end
		if type(store.level) == "table" and type(store.level.locked_towers) == "table" then
			if template_name ~= nil and list_contains(store.level.locked_towers, template_name) then
				return true
			end
			if target_name ~= nil and target_name ~= template_name and list_contains(store.level.locked_towers, target_name) then
				return true
			end
		end
		if type(store.locked_towers) == "table" then
			if template_name ~= nil and list_contains(store.locked_towers, template_name) then
				return true
			end
			if target_name ~= nil and target_name ~= template_name and list_contains(store.locked_towers, target_name) then
				return true
			end
		end
		return false
	end

	local function serialize_tower(e, store)
		local tower_menus = safe_require("data.tower_menus_data")
		local entity_db = safe_require("entity_db")
		local gold = finite_num(store.player_gold) or 0

		local t = e.tower
		local is_holder = (e.tower_holder ~= nil)
		local holder_tbl = (type(e.tower_holder) == "table") and e.tower_holder or nil
		local constructing = (t.type == "build_animation")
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
							local price, target_name = resolve_upgrade_price(entity_db, arg)
							local is_locked = is_tower_locked(store, arg, target_name)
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
						elseif act == "tw_unblock" and type(arg) == "string" and holder_tbl ~= nil then
							local price = finite_num(holder_tbl.unblock_price)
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
						-- Other game-specific menu actions (tw_sell, tw_none, tw_point, tw_buy_soldier, tw_buy_attack)
						-- are intentionally skipped here without raising errors.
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

		local rally_range = nil
		if type(e.barrack) == "table" then
			rally_range = finite_num(e.barrack.rally_range)
		end

		local attack_range = nil
		if type(e.attacks) == "table" and not e.attacks.hide_range then
			attack_range = finite_num(e.attacks.range)
		end
		local range_offset = nil
		if type(t.range_offset) == "table" then
			range_offset = { x = round2(t.range_offset.x) or 0, y = round2(t.range_offset.y) or 0 }
		end

		return {
			id = e.id,
			holder_id = t.holder_id,
			template_name = e.template_name,
			type = t.type,
			level = finite_num(t.level),
			is_holder = is_holder,
			constructing = constructing,
			build_name = constructing and e.build_name or nil,
			blocked = (holder_tbl ~= nil and holder_tbl.blocked == true) or false,
			pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil,
			spent = finite_num(t.spent) or 0,
			can_be_sold = (t.can_be_sold == true),
			can_rally = can_rally or (type(e.barrack) == "table"),
			attack_range = attack_range,
			range_offset = range_offset,
			rally_range = rally_range,
			rally_pos = rally_pos,
			build_options = build_options,
			upgrade_options = upgrade_options,
			power_options = power_options,
		}
	end

	local function collect_towers(store)
		local towers = {}
		if type(store.entities) ~= "table" then
			return towers
		end
		for _, e in pairs(store.entities) do
			if type(e) == "table" and type(e.tower) == "table" then
				table.insert(towers, serialize_tower(e, store))
			end
		end
		table.sort(towers, function(a, b)
			return (tonumber(a.holder_id) or tonumber(a.id) or 0) < (tonumber(b.holder_id) or tonumber(b.id) or 0)
		end)
		return towers
	end

	local function find_tower_entity(store, params)
		if type(store.entities) ~= "table" then
			return nil
		end
		if params.tower_id ~= nil then
			local e = store.entities[params.tower_id]
			if type(e) == "table" and type(e.tower) == "table" then
				return e
			end
			local num_id = tonumber(params.tower_id)
			if num_id ~= nil then
				e = store.entities[num_id]
				if type(e) == "table" and type(e.tower) == "table" then
					return e
				end
			end
			return nil
		end
		if params.holder_id ~= nil then
			local target_str = tostring(params.holder_id)
			for _, e in pairs(store.entities) do
				if type(e) == "table" and type(e.tower) == "table" and e.tower.holder_id ~= nil then
					if tostring(e.tower.holder_id) == target_str then
						return e
					end
				end
			end
		end
		return nil
	end

	local function find_replacement_tower(store, holder_id, old_x, old_y)
		if type(store.entities) ~= "table" then
			return nil
		end
		if holder_id ~= nil then
			local target_str = tostring(holder_id)
			for _, e in pairs(store.entities) do
				if type(e) == "table" and type(e.tower) == "table" and e.tower.holder_id ~= nil then
					if tostring(e.tower.holder_id) == target_str then
						return e
					end
				end
			end
		end
		if old_x and old_y then
			local best, best_d = nil, 1e9
			for _, e in pairs(store.entities) do
				if type(e) == "table" and type(e.tower) == "table" and type(e.pos) == "table" then
					local d = vec_dist(e.pos.x, e.pos.y, old_x, old_y)
					if d < best_d and d < 5 then
						best, best_d = e, d
					end
				end
			end
			return best
		end
		return nil
	end

	local function collect_hero_entities(g)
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
		return hero_entities
	end

	local function get_primary_gui_hero(g)
		if type(g.game_gui) == "table" and type(g.game_gui.heroes) == "table" then
			if type(g.game_gui.heroes[1]) ~= "table" then
				return nil
			end
			local hid = g.game_gui.heroes[1].hero_id
			if hid ~= nil and type(g.game_gui.entity_by_id) == "function" then
				local ok, he = pcall(g.game_gui.entity_by_id, g.game_gui, hid)
				if ok and type(he) == "table" then
					return he
				end
			elseif hid ~= nil and type(g.store.entities) == "table" then
				return g.store.entities[hid]
			end
			return nil
		end
		local list = collect_hero_entities(g)
		return list[1]
	end

	local function collect_heroes(g)
		local hero_entities = collect_hero_entities(g)
		local heroes = {}
		for _, h in ipairs(hero_entities) do
			local skills = {}
			if type(h.hero) == "table" and type(h.hero.skills) == "table" then
				for sname, sdata in pairs(h.hero.skills) do
					if type(sdata) == "table" then
						table.insert(skills, {
							name = tostring(sname),
							level = finite_num(sdata.level) or 0,
							controller_name = type(sdata.controller_name) == "string" and sdata.controller_name or nil,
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

	local function inspect_ability(g, spec)
		if type(g.game_gui) ~= "table" then
			return nil, nil
		end
		local btn = g.game_gui[spec.key]
		if type(btn) ~= "table" then
			return nil, nil
		end
		local store = g.store
		local now_ts = finite_num(store.ts) or finite_num(store.tick_ts) or 0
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
		local cd_start_ts = (type(btn.cooldown_view) == "table" and finite_num(btn.cooldown_view.start_ts))
			or finite_num(btn.start_ts)
		if mode == "cooldown" and cd_start_ts ~= nil then
			cd_rem = math.max(0, cd_total - (now_ts - cd_start_ts))
		elseif mode == "locked" then
			cd_rem = nil
		end

		local target_mode = "point"
		local controller_name = nil
		local unusable_reason = nil

		if mode == "locked" then
			unusable_reason = "ABILITY_LOCKED"
		elseif mode == "cooldown" then
			unusable_reason = "ABILITY_COOLDOWN"
		elseif disabled or not (mode == "default" or mode == "unlocked" or mode == "ready" or mode == "selected" or mode == "highlighted") then
			unusable_reason = "ABILITY_DISABLED"
		end

		if spec.slot == 3 then
			local he = get_primary_gui_hero(g)
			if not he then
				if not unusable_reason then
					unusable_reason = "HERO_ABSENT"
				end
			else
				local ult = type(he.hero) == "table" and type(he.hero.skills) == "table" and he.hero.skills.ultimate or nil
				if type(ult) == "table" and type(ult.controller_name) == "string" then
					controller_name = ult.controller_name
					local entity_db = safe_require("entity_db")
					if entity_db and type(entity_db.get_template) == "function" then
						local ok_t, ut = pcall(entity_db.get_template, entity_db, controller_name)
						if ok_t and type(ut) == "table" and ut.can_fire_fn == nil then
							target_mode = "point_or_global"
						end
					end
				end
				if type(he.health) == "table" and he.health.dead == true then
					if not unusable_reason then
						unusable_reason = "HERO_DEAD"
					end
				elseif not controller_name then
					if not unusable_reason then
						unusable_reason = "HERO_NO_ULTIMATE"
					end
				end
			end
		end

		local usable = (unusable_reason == nil)
		return {
			slot = spec.slot,
			id = spec.id,
			kind = spec.kind,
			target_mode = target_mode,
			controller_name = controller_name,
			mode = mode,
			ready = usable,
			usable = usable,
			unusable_reason = unusable_reason,
			disabled = disabled,
			cooldown_remaining = cd_rem ~= nil and round2(cd_rem) or nil,
			cooldown_total = round2(cd_total),
		}, btn
	end

	local function collect_abilities(g)
		local abilities = {}
		for _, spec in ipairs(ABILITY_SPECS) do
			local info = inspect_ability(g, spec)
			if info then
				table.insert(abilities, info)
			end
		end
		return abilities
	end

	local function list_usable_ability_ids(g)
		local ready_ids = {}
		for _, ab in ipairs(collect_abilities(g)) do
			if ab.usable then
				table.insert(ready_ids, ab.id)
			end
		end
		return ready_ids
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
						lives_cost = (type(e.enemy) == "table" and finite_num(e.enemy.lives_cost)) or 1,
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
				local step = math.max(1, math.floor(node_count / 24))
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
			local start_pos = (#waypoints > 0) and { x = waypoints[1].x, y = waypoints[1].y } or nil
			local exit_pos = (#waypoints > 0) and { x = waypoints[#waypoints].x, y = waypoints[#waypoints].y } or nil
			table.insert(paths, {
				path_index = pi,
				active = active,
				node_count = node_count,
				start_pos = start_pos,
				exit_pos = exit_pos,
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

	-- ============================================================
	-- Native Battle Signal Registration & Telemetry Polling
	-- ============================================================

	local function register_battle_signals()
		if M.signals_registered then
			return
		end
		local sig = safe_require("hump.signal")
		if type(sig) ~= "table" or type(sig.register) ~= "function" then
			return
		end

		-- Fired by systems.lua goal_line P#45 L1478 right before store.lives = clamp(lives - e.enemy.lives_cost)
		sig.register("enemy-reached-goal", function(e)
			pcall(function()
				local g = get_live_game()
				if not g then
					return
				end
				local store = g.store
				local lives_before = finite_num(store.lives) or 0
				local cost = (type(e) == "table" and type(e.enemy) == "table" and finite_num(e.enemy.lives_cost)) or 1
				local lives_after = math.max(0, lives_before - cost)
				-- Sync tracker.last_lives so polling fallback does not double-record this leak
				M.tracker.last_lives = lives_after

				local f_flying = rawget(_G, "F_FLYING")
				local flying = false
				if f_flying and type(e) == "table" and type(e.vis) == "table" and type(e.vis.flags) == "number" then
					flying = (bit.band(e.vis.flags, f_flying) ~= 0)
				end
				push_event("enemy_leaked", {
					enemy_id = type(e) == "table" and e.id or nil,
					template_name = type(e) == "table" and e.template_name or "unknown",
					path_index = (type(e) == "table" and type(e.nav_path) == "table") and e.nav_path.pi or nil,
					lives_cost = cost,
					lives_before = lives_before,
					lives_after = lives_after,
					armor = (type(e) == "table" and type(e.health) == "table") and (round2(e.health.armor) or 0) or 0,
					magic_armor = (type(e) == "table" and type(e.health) == "table") and (round2(e.health.magic_armor) or 0) or 0,
					flying = flying,
					idle_gold = finite_num(store.player_gold) or 0,
					ready_abilities = list_usable_ability_ids(g),
				}, g)
			end)
		end)

		sig.register("game-victory", function(store)
			pcall(function()
				local g = get_live_game()
				if not g or M.tracker.last_outcome_reported then
					return
				end
				M.tracker.last_outcome_reported = true
				push_event("game_outcome", {
					result = "victory",
					outcome = serialize_game_outcome((store or g.store).game_outcome),
					lives = finite_num((store or g.store).lives) or 0,
					gold = finite_num((store or g.store).player_gold) or 0,
				}, g)
			end)
		end)

		sig.register("game-defeat", function(store)
			pcall(function()
				local g = get_live_game()
				if not g or M.tracker.last_outcome_reported then
					return
				end
				M.tracker.last_outcome_reported = true
				push_event("game_outcome", {
					result = "defeat",
					outcome = serialize_game_outcome((store or g.store).game_outcome),
					lives = finite_num((store or g.store).lives) or 0,
					gold = finite_num((store or g.store).player_gold) or 0,
				}, g)
			end)
		end)

		M.signals_registered = true
	end

	local function sync_battle_tracker(g)
		if not g then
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
			M.tracker.last_wave_number = finite_num(store.wave_group_number) or 0
			M.tracker.last_lives = finite_num(store.lives)
			M.tracker.run_start_tick_ts = finite_num(store.tick_ts) or 0
			M.tracker.was_paused = (store.paused == true)
			push_event("battle_start", {
				level_idx = store.level_idx,
				level_mode = store.level_mode,
				level_difficulty = store.level_difficulty,
				initial_lives = finite_num(store.lives) or 0,
				initial_gold = finite_num(store.player_gold) or 0,
			}, g)
		end

		-- Fallback outcome telemetry (covers cases where game_outcome is set without firing signal)
		if store.game_outcome ~= nil and not M.tracker.last_outcome_reported then
			M.tracker.last_outcome_reported = true
			local out_s = serialize_game_outcome(store.game_outcome)
			local res_str = (out_s and out_s.victory == true) and "victory" or "defeat"
			push_event("game_outcome", {
				result = res_str,
				outcome = out_s,
				lives = finite_num(store.lives) or 0,
				gold = finite_num(store.player_gold) or 0,
			}, g)
		end
	end

	-- Polls telemetry events (lives delta fallback, wave transitions, hero death/revive) and evaluates all 7 auto-pause triggers.
	local function poll_events_and_auto_pause(g)
		if not is_in_active_battle(g) then
			return
		end
		local store = g.store

		-- Fallback lives-drop telemetry (handles multi-life drops if signal wasn't fired)
		local cur_lives = finite_num(store.lives)
		if cur_lives ~= nil then
			if M.tracker.last_lives ~= nil and cur_lives < M.tracker.last_lives then
				local delta = M.tracker.last_lives - cur_lives
				push_event("enemy_leaked", {
					enemy_id = nil,
					template_name = "unknown_lives_drop",
					path_index = nil,
					lives_cost = delta,
					lives_before = M.tracker.last_lives,
					lives_after = cur_lives,
					armor = 0,
					magic_armor = 0,
					flying = false,
					idle_gold = finite_num(store.player_gold) or 0,
					ready_abilities = list_usable_ability_ids(g),
				}, g)
			end
			M.tracker.last_lives = cur_lives
		end

		-- Track wave transitions & hero death/revive events even if auto_pause is disabled
		local wave_just_started = nil
		local cur_wave = finite_num(store.wave_group_number) or 0
		if cur_wave > (M.tracker.last_wave_number or 0) then
			M.tracker.last_wave_number = cur_wave
			wave_just_started = cur_wave
			push_event("wave_start", { wave = cur_wave, gold = finite_num(store.player_gold) or 0 }, g)
		end

		local hero_just_died = nil
		local hero_low_hp_hit = nil
		local low_hp_thresh = finite_num(M.auto_pause.hero_low_hp) or 0
		local heroes = collect_hero_entities(g)
		for _, h in ipairs(heroes) do
			local hid = h.id
			if hid ~= nil and type(h.health) == "table" then
				local is_dead = (h.health.dead == true)
				local prev_dead = M.tracker.hero_dead_state[hid]
				if prev_dead == nil then
					M.tracker.hero_dead_state[hid] = is_dead
					if is_dead then
						hero_just_died = { hero_id = hid, template_name = h.template_name }
						push_event("hero_died", {
							hero_id = hid,
							template_name = h.template_name,
							pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
						}, g)
					end
				elseif (not prev_dead) and is_dead then
					M.tracker.hero_dead_state[hid] = true
					M.tracker.hero_low_hp_alerted[hid] = nil
					hero_just_died = { hero_id = hid, template_name = h.template_name }
					push_event("hero_died", {
						hero_id = hid,
						template_name = h.template_name,
						pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
					}, g)
				elseif prev_dead and (not is_dead) then
					M.tracker.hero_dead_state[hid] = false
					M.tracker.hero_low_hp_alerted[hid] = nil
					push_event("hero_revived", { hero_id = hid, template_name = h.template_name }, g)
				end

				if (not is_dead) and low_hp_thresh > 0 then
					local hp = finite_num(h.health.hp)
					local hp_max = finite_num(h.health.hp_max)
					if hp ~= nil and hp_max ~= nil and hp_max > 0 then
						local ratio = hp / hp_max
						if ratio <= low_hp_thresh then
							if not M.tracker.hero_low_hp_alerted[hid] then
								M.tracker.hero_low_hp_alerted[hid] = true
								if not hero_low_hp_hit then
									hero_low_hp_hit = {
										hero_id = hid,
										template_name = h.template_name,
										hp = round2(hp),
										hp_max = round2(hp_max),
										hp_ratio = round2(ratio),
									}
								end
							end
						elseif ratio >= math.min(1.0, low_hp_thresh + 0.1) then
							M.tracker.hero_low_hp_alerted[hid] = nil
						end
					end
				end
			end
		end

		-- Re-arm gold_threshold once gold drops below threshold
		local cur_gold = finite_num(store.player_gold) or 0
		local gold_thresh = finite_num(M.auto_pause.gold_threshold) or 0
		if gold_thresh > 0 and cur_gold < gold_thresh then
			M.tracker.gold_threshold_armed = true
		end

		-- Evaluate auto-pause triggers only when enabled and currently unpaused
		if not M.auto_pause.enabled then
			return
		end
		if store.paused == true then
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
		if wave_just_started ~= nil and M.auto_pause.wave_start then
			trigger_reason = "wave_start"
			trigger_detail = { wave = wave_just_started }
		end

		-- 2. hero_died
		if not trigger_reason and hero_just_died ~= nil and M.auto_pause.hero_died then
			trigger_reason = "hero_died"
			trigger_detail = hero_just_died
		end

		-- 3. hero_low_hp
		if not trigger_reason and hero_low_hp_hit ~= nil then
			trigger_reason = "hero_low_hp"
			trigger_detail = hero_low_hp_hit
		end

		-- 4 & 5. new_enemy_type & leak_danger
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

		-- 6. gold_threshold (armed latch prevents infinite re-pause until gold drops below threshold or reconfigured)
		if not trigger_reason and gold_thresh > 0 and M.tracker.gold_threshold_armed and cur_gold >= gold_thresh then
			M.tracker.gold_threshold_armed = false
			trigger_reason = "gold_threshold"
			trigger_detail = { gold = cur_gold, threshold = gold_thresh }
		end

		-- 7. max_run_seconds (simulation clock tick_ts)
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

	-- ============================================================
	-- Read-Only, Event & Pause Command Handlers
	-- ============================================================

	local function get_auto_pause_config_copy()
		return {
			enabled = M.auto_pause.enabled,
			wave_start = M.auto_pause.wave_start,
			new_enemy_type = M.auto_pause.new_enemy_type,
			leak_danger = M.auto_pause.leak_danger,
			leak_danger_nodes = M.auto_pause.leak_danger_nodes,
			max_run_seconds = M.auto_pause.max_run_seconds,
			gold_threshold = M.auto_pause.gold_threshold,
			hero_low_hp = M.auto_pause.hero_low_hp,
			hero_died = M.auto_pause.hero_died,
		}
	end

	local function handle_ping()
		local ver = rawget(_G, "version")
		local slot_idx = get_active_slot_idx()
		return {
			ok = true,
			data = {
				game = get_game_id(),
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
			game = get_game_id(),
			screen = get_screen_name(),
			in_battle = in_battle,
			active_slot_idx = slot_idx,
			slot_1_protected = (slot_idx == 1),
			paused = (g and type(g.store) == "table" and g.store.paused == true) or false,
			pause_menu_open = is_pause_menu_open(g),
			notification_open = is_notification_open(g),
			event_seq = M.event_log.next_seq - 1,
			last_auto_pause = M.tracker.last_auto_pause,
			auto_pause_config = get_auto_pause_config_copy(),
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
				next_wave_group_ready = (store.next_wave_group_ready ~= nil and store.next_wave_group_ready ~= false),
				lives = finite_num(store.lives) or 0,
				gold = finite_num(store.player_gold) or 0,
				score = finite_num(store.player_score) or 0,
				tick = finite_num(store.tick) or 0,
				tick_ts = round2(store.tick_ts) or 0,
				tick_length = finite_num(store.tick_length),
				game_outcome = serialize_game_outcome(store.game_outcome),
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

	local function handle_get_events(params)
		params = type(params) == "table" and params or {}
		local since_seq = finite_num(params.since_seq) or 0
		local limit = finite_num(params.limit) or 100
		if limit < 1 then
			limit = 1
		elseif limit > EVENT_LOG_CAPACITY then
			limit = EVENT_LOG_CAPACITY
		end

		local out = {}
		for _, ev in ipairs(M.event_log.items) do
			if ev.seq > since_seq then
				table.insert(out, ev)
				if #out >= limit then
					break
				end
			end
		end

		return {
			ok = true,
			data = {
				events = out,
				last_seq = M.event_log.next_seq - 1,
				dropped = M.event_log.dropped,
			},
		}
	end

	local function handle_set_paused(params)
		params = type(params) == "table" and params or {}
		if type(params.paused) ~= "boolean" then
			return err_resp("INVALID_PARAMS", "Field 'paused' must be a boolean")
		end
		local g = get_live_game()
		if not is_in_active_battle(g) then
			return err_resp("NOT_IN_BATTLE", "Cannot change pause state outside an active battle")
		end
		local pause_menu_open = is_pause_menu_open(g)
		if (not params.paused) and pause_menu_open then
			return err_resp("PAUSE_MENU_OPEN", "Cannot unpause while native ESC pause menu is open")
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
			return err_resp("INVALID_PARAMS", "Params must be a JSON object")
		end
		local bool_fields = { "enabled", "wave_start", "new_enemy_type", "leak_danger", "hero_died" }
		for _, k in ipairs(bool_fields) do
			if params[k] ~= nil then
				if type(params[k]) ~= "boolean" then
					return err_resp("INVALID_PARAMS", "Field '" .. k .. "' must be a boolean")
				end
				M.auto_pause[k] = params[k]
			end
		end
		if params.leak_danger_nodes ~= nil then
			local v = finite_num(params.leak_danger_nodes)
			if not v or v < 0 then
				return err_resp("INVALID_PARAMS", "Field 'leak_danger_nodes' must be a non-negative number")
			end
			M.auto_pause.leak_danger_nodes = v
		end
		if params.max_run_seconds ~= nil then
			local v = finite_num(params.max_run_seconds)
			if not v or v < 0 then
				return err_resp("INVALID_PARAMS", "Field 'max_run_seconds' must be a non-negative number")
			end
			M.auto_pause.max_run_seconds = v
		end
		if params.gold_threshold ~= nil then
			local v = finite_num(params.gold_threshold)
			if not v or v < 0 then
				return err_resp("INVALID_PARAMS", "Field 'gold_threshold' must be a non-negative number")
			end
			M.auto_pause.gold_threshold = v
			M.tracker.gold_threshold_armed = true
		end
		if params.hero_low_hp ~= nil then
			local v = finite_num(params.hero_low_hp)
			if not v or v < 0 or v >= 1 then
				return err_resp("INVALID_PARAMS", "Field 'hero_low_hp' must be in [0, 1)")
			end
			M.auto_pause.hero_low_hp = v
			M.tracker.hero_low_hp_alerted = {}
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
				auto_pause_config = get_auto_pause_config_copy(),
			},
		}
	end

	-- ============================================================
	-- Native "Front-Door" Write Command Handlers
	-- ============================================================

	local function get_tower_menu_items(e)
		local tower_menus = safe_require("data.tower_menus_data")
		if type(tower_menus) ~= "table" or type(e.tower) ~= "table" then
			return nil
		end
		local by_type = tower_menus[e.tower.type]
		if type(by_type) ~= "table" then
			return nil
		end
		return by_type[e.tower.level]
	end

	local function handle_build_tower(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		if type(params.template) ~= "string" or #params.template == 0 then
			return err_resp("INVALID_PARAMS", "Field 'template' must be a non-empty string")
		end

		local store = g.store
		local e = find_tower_entity(store, params)
		if not e then
			return err_resp("INVALID_TARGET", "Tower holder not found")
		end
		if e.tower.type == "build_animation" then
			return err_resp("TOWER_UNDER_CONSTRUCTION", "Slot is currently under construction")
		end
		if e.tower_holder == nil then
			return err_resp("NOT_A_HOLDER", "Target entity is already a built tower; use upgrade_tower")
		end
		local holder_tbl = (type(e.tower_holder) == "table") and e.tower_holder or nil
		if holder_tbl and holder_tbl.blocked == true then
			return err_resp("HOLDER_BLOCKED", "Tower holder is blocked; use upgrade_tower to unblock first")
		end

		local menu_items = get_tower_menu_items(e)
		if type(menu_items) ~= "table" then
			return err_resp("INVALID_BUILD_OPTION", "No build menu found for holder type=" .. tostring(e.tower.type))
		end

		local entity_db = safe_require("entity_db")
		local matched_arg = nil
		local matched_price = nil
		local matched_target = nil

		for _, item in ipairs(menu_items) do
			if type(item) == "table" and item.action == "tw_upgrade" and type(item.action_arg) == "string" then
				local price, target_name = resolve_upgrade_price(entity_db, item.action_arg)
				if item.action_arg == params.template or target_name == params.template then
					if is_tower_locked(store, item.action_arg, target_name) then
						return err_resp("TOWER_LOCKED", "Tower template is locked in this stage: " .. tostring(params.template))
					end
					matched_arg = item.action_arg
					matched_price = price
					matched_target = target_name or item.action_arg
					break
				end
			end
		end

		if not matched_arg then
			return err_resp("INVALID_BUILD_OPTION", "Template not buildable on this holder: " .. tostring(params.template))
		end
		if matched_price == nil then
			return err_resp("PRICE_UNKNOWN", "Could not resolve gold price for " .. tostring(matched_arg))
		end
		local gold_before = finite_num(store.player_gold) or 0
		if gold_before < matched_price then
			return err_resp("INSUFFICIENT_GOLD", string.format("Need %d gold, have %d", matched_price, gold_before), {
				required = matched_price,
				gold = gold_before,
			})
		end

		local old_id = e.id
		local holder_id = e.tower.holder_id
		local old_x = type(e.pos) == "table" and e.pos.x or nil
		local old_y = type(e.pos) == "table" and e.pos.y or nil

		e.tower.upgrade_to = matched_arg
		emit_signal("tower-built", e)

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return store.entities[old_id] == nil
		end)
		local new_e = find_replacement_tower(store, holder_id, old_x, old_y)
		local gold_after = finite_num(store.player_gold) or 0

		return {
			ok = true,
			data = {
				action = "build_tower",
				template = matched_arg,
				target_template = matched_target,
				settled = settled,
				pulse_ticks = pulse_ticks,
				cost = gold_before - gold_after,
				gold = gold_after,
				tick = finite_num(store.tick) or 0,
				tower = new_e and serialize_tower(new_e, store) or nil,
			},
		}
	end

	local function handle_upgrade_tower(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end

		local store = g.store
		local e = find_tower_entity(store, params)
		if not e then
			return err_resp("INVALID_TARGET", "Tower not found")
		end
		if e.tower.type == "build_animation" then
			return err_resp("TOWER_UNDER_CONSTRUCTION", "Tower is still under construction")
		end
		local holder_tbl = (type(e.tower_holder) == "table") and e.tower_holder or nil
		if e.tower_holder ~= nil and not (holder_tbl and holder_tbl.blocked == true) then
			return err_resp("IS_EMPTY_HOLDER", "Target is an empty tower holder; use build_tower")
		end

		local menu_items = get_tower_menu_items(e)
		if type(menu_items) ~= "table" then
			return err_resp("NO_UPGRADE_AVAILABLE", "No upgrade menu found for tower type=" .. tostring(e.tower.type))
		end

		local entity_db = safe_require("entity_db")
		local unlocked = {}
		local locked_match = nil

		for _, item in ipairs(menu_items) do
			if type(item) == "table" and (item.action == "tw_upgrade" or item.action == "tw_unblock") and type(item.action_arg) == "string" then
				local price, target_name
				if item.action == "tw_unblock" and holder_tbl then
					price = finite_num(holder_tbl.unblock_price)
					target_name = item.action_arg
				else
					price, target_name = resolve_upgrade_price(entity_db, item.action_arg)
				end
				local is_locked = is_tower_locked(store, item.action_arg, target_name)
				if is_locked then
					if params.template == nil or params.template == item.action_arg or params.template == target_name then
						locked_match = item.action_arg
					end
				else
					table.insert(unlocked, {
						action = item.action,
						action_arg = item.action_arg,
						target_name = target_name or item.action_arg,
						price = price,
					})
				end
			end
		end

		local chosen = nil
		if params.template ~= nil then
			if type(params.template) ~= "string" or #params.template == 0 then
				return err_resp("INVALID_PARAMS", "Field 'template' must be a non-empty string when provided")
			end
			for _, opt in ipairs(unlocked) do
				if opt.action_arg == params.template or opt.target_name == params.template then
					chosen = opt
					break
				end
			end
			if not chosen then
				if locked_match then
					return err_resp("UPGRADE_LOCKED", "Upgrade is locked in this stage: " .. tostring(locked_match), {
						template = locked_match,
					})
				end
				return err_resp("INVALID_UPGRADE", "Template is not a valid upgrade for this tower: " .. tostring(params.template))
			end
		else
			if #unlocked == 1 then
				chosen = unlocked[1]
			elseif #unlocked == 0 then
				if locked_match then
					return err_resp("UPGRADE_LOCKED", "Upgrade is locked in this stage: " .. tostring(locked_match), {
						template = locked_match,
					})
				end
				return err_resp("NO_UPGRADE_AVAILABLE", "Tower has no further upgrades")
			else
				local names = {}
				for _, opt in ipairs(unlocked) do
					table.insert(names, opt.action_arg)
				end
				return err_resp("AMBIGUOUS_UPGRADE", "Multiple upgrade branches available; specify 'template'", {
					options = names,
				})
			end
		end

		if chosen.price == nil then
			return err_resp("PRICE_UNKNOWN", "Could not resolve upgrade price for " .. tostring(chosen.action_arg))
		end
		local gold_before = finite_num(store.player_gold) or 0
		if gold_before < chosen.price then
			return err_resp("INSUFFICIENT_GOLD", string.format("Need %d gold, have %d", chosen.price, gold_before), {
				required = chosen.price,
				gold = gold_before,
			})
		end

		local old_id = e.id
		local holder_id = e.tower.holder_id
		local old_x = type(e.pos) == "table" and e.pos.x or nil
		local old_y = type(e.pos) == "table" and e.pos.y or nil

		e.tower.upgrade_to = chosen.action_arg
		emit_signal("tower-built", e)

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return store.entities[old_id] == nil
		end)
		local new_e = find_replacement_tower(store, holder_id, old_x, old_y)
		local gold_after = finite_num(store.player_gold) or 0

		return {
			ok = true,
			data = {
				action = "upgrade_tower",
				template = chosen.action_arg,
				settled = settled,
				pulse_ticks = pulse_ticks,
				cost = gold_before - gold_after,
				gold = gold_after,
				tick = finite_num(store.tick) or 0,
				tower = new_e and serialize_tower(new_e, store) or nil,
			},
		}
	end

	local function handle_buy_tower_power(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		if type(params.power) ~= "string" or #params.power == 0 then
			return err_resp("INVALID_PARAMS", "Field 'power' must be a non-empty string")
		end

		local store = g.store
		local e = find_tower_entity(store, params)
		if not e then
			return err_resp("INVALID_TARGET", "Tower not found")
		end
		if e.tower.type == "build_animation" then
			return err_resp("TOWER_UNDER_CONSTRUCTION", "Tower is still under construction")
		end

		local menu_items = get_tower_menu_items(e)
		local in_menu = false
		if type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "upgrade_power" and item.action_arg == params.power then
					in_menu = true
					break
				end
			end
		end
		if not in_menu or type(e.powers) ~= "table" or type(e.powers[params.power]) ~= "table" then
			return err_resp("INVALID_POWER", "Power not available on this tower: " .. tostring(params.power))
		end

		local p = e.powers[params.power]
		local cur_level = finite_num(p.level) or 0
		local max_level = finite_num(p.max_level) or 0
		if cur_level >= max_level then
			return err_resp("POWER_MAXED", "Tower power is already at max level: " .. tostring(params.power))
		end

		local cost = (cur_level == 0) and finite_num(p.price_base) or finite_num(p.price_inc)
		if cost == nil then
			return err_resp("PRICE_UNKNOWN", "Could not resolve power cost for " .. tostring(params.power))
		end
		local gold_before = finite_num(store.player_gold) or 0
		if gold_before < cost then
			return err_resp("INSUFFICIENT_GOLD", string.format("Need %d gold, have %d", cost, gold_before), {
				required = cost,
				gold = gold_before,
			})
		end

		p.level = cur_level + 1
		p.changed = true
		store.player_gold = gold_before - cost
		e.tower.spent = (finite_num(e.tower.spent) or 0) + cost
		emit_signal("tower-power-upgraded", e, params.power)

		local pulse_ticks = pulse_sim_ticks(g, 1, nil)
		return {
			ok = true,
			data = {
				action = "buy_tower_power",
				power = params.power,
				new_level = p.level,
				max_level = max_level,
				settled = true,
				pulse_ticks = pulse_ticks,
				cost = cost,
				gold = finite_num(store.player_gold) or 0,
				tick = finite_num(store.tick) or 0,
				tower = serialize_tower(e, store),
			},
		}
	end

	local function handle_sell_tower(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end

		local store = g.store
		local e = find_tower_entity(store, params)
		if not e then
			return err_resp("INVALID_TARGET", "Tower not found")
		end
		if e.tower.type == "build_animation" then
			return err_resp("TOWER_UNDER_CONSTRUCTION", "Cannot sell tower while under construction")
		end
		if e.tower_holder ~= nil then
			return err_resp("CANNOT_SELL_HOLDER", "Cannot sell an empty tower holder")
		end
		if e.tower.can_be_sold ~= true then
			return err_resp("CANNOT_SELL_TOWER", "Tower cannot be sold")
		end

		local old_id = e.id
		local holder_id = e.tower.holder_id
		local old_x = type(e.pos) == "table" and e.pos.x or nil
		local old_y = type(e.pos) == "table" and e.pos.y or nil
		local gold_before = finite_num(store.player_gold) or 0

		e.tower.sell = true

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return store.entities[old_id] == nil
		end)
		local new_e = find_replacement_tower(store, holder_id, old_x, old_y)
		local gold_after = finite_num(store.player_gold) or 0

		return {
			ok = true,
			data = {
				action = "sell_tower",
				settled = settled,
				pulse_ticks = pulse_ticks,
				refund = gold_after - gold_before,
				gold = gold_after,
				tick = finite_num(store.tick) or 0,
				tower = new_e and serialize_tower(new_e, store) or nil,
			},
		}
	end

	local function handle_set_rally_point(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		local wx = finite_num(params.x)
		local wy = finite_num(params.y)
		if wx == nil or wy == nil then
			return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' must be finite numbers")
		end

		local store = g.store
		local e = find_tower_entity(store, params)
		if not e then
			return err_resp("INVALID_TARGET", "Tower not found")
		end
		if e.tower.type == "build_animation" then
			return err_resp("TOWER_UNDER_CONSTRUCTION", "Cannot set rally point while barrack is under construction")
		end
		if type(e.barrack) ~= "table" then
			return err_resp("NOT_A_BARRACK", "Target tower does not support rally points")
		end

		local ox = (type(e.tower.range_offset) == "table" and finite_num(e.tower.range_offset.x)) or 0
		local oy = (type(e.tower.range_offset) == "table" and finite_num(e.tower.range_offset.y)) or 0
		local center = make_vec((e.pos and e.pos.x or 0) + ox, (e.pos and e.pos.y or 0) + oy)
		local pt = make_vec(wx, wy)
		local U = safe_require("utils")
		local rally_range = finite_num(e.barrack.rally_range)
		if rally_range ~= nil then
			local inside
			if type(U) == "table" and type(U.is_inside_ellipse) == "function" then
				inside = U.is_inside_ellipse(pt, center, rally_range)
			else
				local dx = wx - center.x
				local dy = (wy - center.y) / 0.7
				inside = (dx * dx + dy * dy) <= (rally_range * rally_range)
			end
			if not inside then
				return err_resp("OUT_OF_RANGE", "Rally point is outside barrack rally range")
			end
		end

		if not e.barrack.rally_anywhere then
			local P = safe_require("path_db")
			local GR = safe_require("grid_db")
			local nf_rally = rawget(_G, "NF_RALLY")
			if type(P) == "table" and type(P.valid_node_nearby) == "function" then
				if not P:valid_node_nearby(wx, wy, nil, nf_rally) then
					return err_resp("INVALID_TERRAIN", "Rally point has no valid path node nearby")
				end
			end
			if type(GR) == "table" and type(GR.cell_is_only) == "function" and e.barrack.rally_terrains ~= nil then
				if not GR:cell_is_only(wx, wy, e.barrack.rally_terrains) then
					return err_resp("INVALID_TERRAIN", "Rally point terrain is not walkable for barrack soldiers")
				end
			end
		end

		e.barrack.rally_pos = make_vec(wx, wy)
		e.barrack.rally_new = true
		queue_sound("GUIPlaceRallyPoint")
		if type(g.game_gui) == "table" and type(g.game_gui.show_rally_flag) == "function" then
			pcall(g.game_gui.show_rally_flag, g.game_gui, wx, wy)
		end

		return {
			ok = true,
			data = {
				action = "set_rally_point",
				tower_id = e.id,
				holder_id = e.tower.holder_id,
				rally_pos = { x = round2(wx), y = round2(wy) },
			},
		}
	end

	local function handle_move_hero(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		local wx = finite_num(params.x)
		local wy = finite_num(params.y)
		if wx == nil or wy == nil then
			return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' must be finite numbers")
		end

		local heroes = collect_hero_entities(g)
		if #heroes == 0 then
			return err_resp("HERO_ABSENT", "No hero entity is currently on the battlefield")
		end
		local h = nil
		if params.hero_id ~= nil then
			for _, cand in ipairs(heroes) do
				if cand.id == params.hero_id or tostring(cand.id) == tostring(params.hero_id) then
					h = cand
					break
				end
			end
			if not h then
				return err_resp("INVALID_TARGET", "Hero not found: " .. tostring(params.hero_id))
			end
		else
			h = heroes[1]
		end

		if type(h.health) == "table" and h.health.dead == true then
			return err_resp("HERO_DEAD", "Cannot move hero while dead")
		end
		if type(h.nav_rally) ~= "table" then
			return err_resp("INVALID_TARGET", "Hero entity lacks nav_rally component")
		end

		local P = safe_require("path_db")
		local GR = safe_require("grid_db")
		local nf_rally = rawget(_G, "NF_RALLY")
		if h.nav_rally.requires_node_nearby then
			if type(P) == "table" and type(P.valid_node_nearby) == "function" then
				if not P:valid_node_nearby(wx, wy, nil, nf_rally) then
					return err_resp("INVALID_TERRAIN", "Hero destination has no valid path node nearby")
				end
			end
		end
		if type(h.nav_grid) == "table" and h.nav_grid.valid_terrains_dest ~= nil then
			if type(GR) == "table" and type(GR.cell_is_only) == "function" then
				if not GR:cell_is_only(wx, wy, h.nav_grid.valid_terrains_dest) then
					return err_resp("INVALID_TERRAIN", "Hero destination terrain is invalid")
				end
			end
		end

		local can_teleport = (type(h.teleport) == "table"
			and not h.teleport.disabled
			and type(h.pos) == "table"
			and finite_num(h.teleport.min_distance) ~= nil
			and vec_dist(wx, wy, h.pos.x, h.pos.y) > h.teleport.min_distance)

		local wp = nil
		if not can_teleport and type(h.nav_grid) == "table" and not h.nav_grid.ignore_waypoints then
			if type(GR) == "table" and type(GR.find_waypoints) == "function" then
				wp = GR:find_waypoints(h.pos, h.nav_rally.pos, make_vec(wx, wy), h.nav_grid.valid_terrains)
				if not wp then
					return err_resp("UNREACHABLE_TARGET", "Hero cannot pathfind to destination")
				end
			end
		end

		if type(h.nav_grid) == "table" and not h.nav_grid.ignore_waypoints and wp ~= nil then
			h.nav_grid.waypoints = wp
		end
		h.nav_rally.new = true
		h.nav_rally.pos = make_vec(wx, wy)
		h.nav_rally.center = make_vec(wx, wy)
		if type(g.game_gui) == "table" and type(g.game_gui.show_point_confirm) == "function" then
			pcall(g.game_gui.show_point_confirm, g.game_gui, wx, wy)
		end

		return {
			ok = true,
			data = {
				action = "move_hero",
				hero_id = h.id,
				template_name = h.template_name,
				rally_pos = { x = round2(wx), y = round2(wy) },
			},
		}
	end

	local function resolve_ability_spec(params)
		if params.slot ~= nil then
			local s = tonumber(params.slot)
			for _, spec in ipairs(ABILITY_SPECS) do
				if spec.slot == s then
					return spec
				end
			end
		end
		if type(params.ability_id) == "string" then
			for _, spec in ipairs(ABILITY_SPECS) do
				if spec.id == params.ability_id or spec.kind == params.ability_id then
					return spec
				end
			end
		end
		return nil
	end

	local function format_supported_abilities()
		local ids = {}
		local slots = {}
		for _, spec in ipairs(ABILITY_SPECS) do
			table.insert(ids, "'" .. tostring(spec.id) .. "'")
			table.insert(slots, tostring(spec.slot))
		end
		return string.format("Specify valid 'ability_id' (%s) or 'slot' (%s)", table.concat(ids, "/"), table.concat(slots, "/"))
	end

	local function handle_cast_ability(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		local spec = resolve_ability_spec(params)
		if not spec then
			return err_resp("INVALID_ABILITY", format_supported_abilities())
		end

		local info, btn = inspect_ability(g, spec)
		if not info or not btn then
			return err_resp("ABILITY_UNAVAILABLE", "Ability button not found: " .. spec.id)
		end
		if not info.usable then
			return err_resp(info.unusable_reason or "ABILITY_UNAVAILABLE", "Ability cannot be cast: " .. tostring(info.unusable_reason), {
				ability = info,
			})
		end

		local wx = finite_num(params.x)
		local wy = finite_num(params.y)
		if wx == nil or wy == nil then
			if info.target_mode == "point_or_global" then
				local he = get_primary_gui_hero(g)
				wx = (he and he.pos and finite_num(he.pos.x)) or 0
				wy = (he and he.pos and finite_num(he.pos.y)) or 0
			else
				return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' must be finite numbers for targeted ability " .. spec.id)
			end
		end

		local store = g.store
		local P = safe_require("path_db")
		local GR = safe_require("grid_db")

		if spec.slot == 1 then
			local t_cliff = rawget(_G, "TERRAIN_CLIFF")
			local t_faerie = rawget(_G, "TERRAIN_FAERIE")
			local t_water = rawget(_G, "TERRAIN_WATER")
			local nf_p1 = rawget(_G, "NF_POWER_1")
			local gui_p1 = rawget(_G, "GUI_MODE_POWER_1")

			if type(GR) == "table" and type(GR.cell_is) == "function" then
				if (t_cliff and GR:cell_is(wx, wy, t_cliff)) or (t_faerie and GR:cell_is(wx, wy, t_faerie)) then
					return err_resp("INVALID_TERRAIN", "power_1 cannot be cast on cliff or faerie terrain")
				end
			end
			local valid = false
			if type(P) == "table" and type(P.valid_node_nearby) == "function" then
				valid = P:valid_node_nearby(wx, wy, 10 / 7, nf_p1) == true
			else
				valid = true
			end
			if not valid and type(store.level) == "table" and type(store.level.fn_can_power) == "function" then
				local ok_fn, res = pcall(store.level.fn_can_power, store.level, gui_p1, make_vec(wx, wy))
				if ok_fn and res then
					valid = true
				end
			end
			if not valid and type(GR) == "table" and type(GR.cell_is) == "function" and t_water then
				valid = GR:cell_is(wx, wy, t_water) == true
			end
			if not valid then
				return err_resp("INVALID_TERRAIN", "power_1 target is not near a valid path or water tile")
			end
		elseif spec.slot == 2 then
			local nf_rally = rawget(_G, "NF_RALLY")
			local t_land = rawget(_G, "TERRAIN_LAND")
			local t_ice = rawget(_G, "TERRAIN_ICE")
			if type(P) == "table" and type(P.valid_node_nearby) == "function" then
				if not P:valid_node_nearby(wx, wy, nil, nf_rally) then
					return err_resp("INVALID_TERRAIN", "power_2 target has no valid path node nearby")
				end
			end
			if type(GR) == "table" and type(GR.cell_is_only) == "function" and t_land and t_ice then
				if not GR:cell_is_only(wx, wy, bit.bor(t_land, t_ice)) then
					return err_resp("INVALID_TERRAIN", "power_2 can only be summoned on land or ice terrain")
				end
			end
		elseif spec.slot == 3 then
			local he = get_primary_gui_hero(g)
			if not he then
				return err_resp("HERO_ABSENT", "Cannot cast hero ultimate without an active hero")
			end
			local ult = type(he.hero) == "table" and type(he.hero.skills) == "table" and he.hero.skills.ultimate or nil
			local entity_db = safe_require("entity_db")
			if type(ult) == "table" and ult.controller_name and entity_db and type(entity_db.get_template) == "function" then
				local ok_t, ut = pcall(entity_db.get_template, entity_db, ult.controller_name)
				if ok_t and type(ut) == "table" and type(ut.can_fire_fn) == "function" then
					local ok_cf, allowed = pcall(ut.can_fire_fn, ut, wx, wy, store)
					if not ok_cf then
						return err_resp("INTERNAL_ERROR", "can_fire_fn error: " .. tostring(allowed))
					end
					if not allowed then
						return err_resp("INVALID_TERRAIN", "power_3 target rejected by hero ultimate can_fire_fn")
					end
				end
			end
		end

		if type(btn.fire) ~= "function" then
			return err_resp("ABILITY_UNAVAILABLE", "Ability button lacks fire() method")
		end
		btn:fire(wx, wy)
		local after_info = inspect_ability(g, spec)

		return {
			ok = true,
			data = {
				action = "cast_ability",
				ability_id = spec.id,
				slot = spec.slot,
				target = { x = round2(wx), y = round2(wy) },
				ability = after_info,
			},
		}
	end

	local function handle_send_next_wave()
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		local store = g.store
		if store.waves_finished == true then
			return err_resp("WAVES_FINISHED", "All waves have already been spawned")
		end
		if store.next_wave_group_ready == nil or store.next_wave_group_ready == false then
			return err_resp("WAVE_NOT_READY", "Next wave is not ready to be called early")
		end

		local wave_before = finite_num(store.wave_group_number) or 0
		local gold_before = finite_num(store.player_gold) or 0
		store.send_next_wave = true

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return (finite_num(store.wave_group_number) or 0) > wave_before
		end)
		local wave_after = finite_num(store.wave_group_number) or 0
		if wave_after > wave_before then
			M.tracker.last_wave_number = wave_after
			push_event("wave_start", { wave = wave_after, gold = finite_num(store.player_gold) or 0, called_early = true }, g)
		end

		return {
			ok = true,
			data = {
				action = "send_next_wave",
				settled = settled,
				pulse_ticks = pulse_ticks,
				wave_group_number = wave_after,
				wave_group_total = finite_num(store.wave_group_total) or 0,
				early_wave_gold_gain = (finite_num(store.player_gold) or 0) - gold_before,
				gold = finite_num(store.player_gold) or 0,
				tick = finite_num(store.tick) or 0,
			},
		}
	end

	local function handle_restart_level()
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_outcome = true, allow_pause_menu = true })
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		if type(g.game_gui) ~= "table" or type(g.game_gui.restart_game) ~= "function" then
			return err_resp("RESTART_UNAVAILABLE", "game_gui:restart_game() is not available")
		end

		M.pending_restart = true
		return {
			ok = true,
			data = {
				action = "restart_level",
				restarting = true,
				deferred = true,
				active_slot_idx = get_active_slot_idx(),
			},
		}
	end

	local function handle_dismiss_notification(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		if not is_notification_open(g) then
			return err_resp("NO_NOTIFICATION_OPEN", "No in-game notification popup is currently open")
		end
		local nv = g.game_gui and g.game_gui.notiview
		if type(nv) ~= "table" or type(nv.hide) ~= "function" then
			return err_resp("NOTIFICATION_UNAVAILABLE", "game_gui.notiview:hide() is not available")
		end

		-- Call native NotificationView:hide() with NO arguments (passing no_transition=true is for multi-page b_next only).
		nv:hide()

		local keep_paused = (params.keep_paused ~= false)
		if keep_paused and type(g.store) == "table" then
			g.store.paused = true
			M.tracker.was_paused = true
		end

		return {
			ok = true,
			data = {
				action = "dismiss_notification",
				dismissing = true,
				notification_open = is_notification_open(g),
				paused = (type(g.store) == "table" and g.store.paused == true) or false,
				tick = (type(g.store) == "table" and finite_num(g.store.tick)) or 0,
			},
		}
	end

	local COMMANDS = {
		ping = handle_ping,
		get_state = handle_get_state,
		get_events = handle_get_events,
		set_paused = handle_set_paused,
		configure_auto_pause = handle_configure_auto_pause,
		build_tower = handle_build_tower,
		upgrade_tower = handle_upgrade_tower,
		buy_tower_power = handle_buy_tower_power,
		sell_tower = handle_sell_tower,
		set_rally_point = handle_set_rally_point,
		move_hero = handle_move_hero,
		cast_ability = handle_cast_ability,
		send_next_wave = handle_send_next_wave,
		dismiss_notification = handle_dismiss_notification,
		restart_level = handle_restart_level,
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
			local client = M.server:accept()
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

	local function execute_pending_restart()
		if not M.pending_restart then
			return
		end
		M.pending_restart = false
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_outcome = true, allow_pause_menu = true })
		if not ok_w then
			log_msg("error", "Deferred restart aborted (%s): %s", tostring(code_w), tostring(msg_w))
			return
		end
		M.reset_tracker("restart_level")
		if type(g.game_gui) == "table" and type(g.game_gui.restart_game) == "function" then
			log_msg("info", "Executing deferred game_gui:restart_game()")
			g.game_gui:restart_game()
			M.reset_tracker("post_restart")
			if type(g.store) == "table" then
				M.tracker.was_paused = (g.store.paused == true)
			end
		end
	end

	function M:init()
		register_battle_signals()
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
		log_msg("info", "Listening on %s:%d (%s, game=%s)", self.host, self.port, self.version, get_game_id())
		return true
	end

	function M:game_init()
		register_battle_signals()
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
			register_battle_signals()
			if self.pending_restart then
				execute_pending_restart()
				return
			end
			local g = get_live_game()
			sync_battle_tracker(g)
			poll_events_and_auto_pause(g)
			accept_clients()
			poll_clients()
		end)
		if not ok then
			self.last_error = tostring(err)
			log_msg("error", "update error: %s", self.last_error)
		end
	end

	return M
end

return BridgeCore
