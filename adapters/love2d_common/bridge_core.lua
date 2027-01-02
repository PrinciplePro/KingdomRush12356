-- adapters/love2d_common/bridge_core.lua
-- Shared LÖVE 0.10.2 / LuaJIT 2.0.4 tactical bridge core for KR1, KR2 (Frontiers), and KR3 (Origins).
-- Provides non-blocking loopback TCP NDJSON server (127.0.0.1:18770), Slot 3-only writes,
-- ring-buffer battle event_log, auto-pause (including tower_blocked & tower_destroyed),
-- native "front-door" write actions (towers, special tower menus, heroes/clones, abilities,
-- tactical interactable click_entity), multi-page notification dismissal, and deferred restart.
-- Never writes to game install directories or game save files.

local socket = require("socket")
local json = require("json")
local bit = require("bit")

local BRIDGE_HOST = "127.0.0.1"
local BRIDGE_PORT = 18770
local BRIDGE_VERSION = "0.9.0"
local MAX_LINE_BYTES = 65536
local MAX_CLIENTS = 4
local MAX_COMMANDS_PER_FRAME = 16
local EVENT_REPLAY = 256
local EVENT_LOG_CAPACITY = 4096
local LEAK_DEFAULTS = {
	leak_danger_nodes = 30, leak_critical_nodes = 10,
	leak_danger_eta = 5, leak_critical_eta = 2,
}

local DEFAULT_ABILITY_SPECS = {
	{ slot = 1, key = "power_1", id = "power_1", kind = "spell" },
	{ slot = 2, key = "power_2", id = "power_2", kind = "reinforcements" },
}

-- Verified empirically from KR1/KR2/KR3 game_templates.lua & game_scripts.lua:
-- Conditional summoners attach a barrack component at build time but only spawn rallyable
-- units once their summon power reaches level >= 1. KR2 `mecha` spawns immediately on build.
local SUMMON_POWER_REQUIREMENTS = {
	sorcerer = "elemental",
	necromancer = "rider",
	frankenstein = "frankie",
	druid = "nature",
}

-- Towers whose script only maintains a single summoned unit (template omits barrack.max_soldiers override).
local SINGLE_SUMMON_TYPES = {
	sorcerer = true,
	necromancer = true,
	frankenstein = true,
	mecha = true,
	baby_ashbite = true,
}

-- Verified from all/constants.lua L106-120 (identical across KR1/KR2/KR3).
local DAMAGE_IMMUNITY_SPECS = {
	{ global = "DAMAGE_TRUE", fallback = 1, tag = "true" },
	{ global = "DAMAGE_PHYSICAL", fallback = 2, tag = "physical" },
	{ global = "DAMAGE_MAGICAL", fallback = 4, tag = "magical" },
	{ global = "DAMAGE_EXPLOSION", fallback = 8, tag = "explosion" },
	{ global = "DAMAGE_ELECTRICAL", fallback = 16, tag = "electrical" },
	{ global = "DAMAGE_POISON", fallback = 32, tag = "poison" },
	{ global = "DAMAGE_INSTAKILL", fallback = 1024, tag = "instakill" },
	{ global = "DAMAGE_DISINTEGRATE", fallback = 2048, tag = "disintegrate" },
	{ global = "DAMAGE_EAT", fallback = 4096, tag = "eat" },
}

-- Verified tactical immunities on e.vis.bans (all/constants.lua L202-237).
local VIS_BAN_IMMUNITY_SPECS = {
	{ global = "F_BLOCK", fallback = 1, tag = "unblockable" },
	{ global = "F_INSTAKILL", fallback = 524288, tag = "instakill" },
	{ global = "F_POISON", fallback = 1048576, tag = "poison" },
	{ global = "F_POLYMORPH", fallback = 2097152, tag = "polymorph" },
	{ global = "F_STUN", fallback = 4194304, tag = "stun" },
	{ global = "F_TELEPORT", fallback = 8388608, tag = "teleport" },
	{ global = "F_FREEZE", fallback = 268435456, tag = "freeze" },
}

-- The adapters' dofile fallback leaves this directory off package.path.
local function require_sibling(name)
	local ok, mod = pcall(require, name)
	if ok then
		return mod
	end
	local dir = string.match(debug.getinfo(1, "S").source, "^@(.*)[/\\][^/\\]+$")
	local chunk, err = loadfile((dir or ".") .. "/" .. name .. ".lua")
	if not chunk then
		error(tostring(mod) .. "\n" .. tostring(err), 0)
	end
	mod = chunk(name)
	package.loaded[name] = mod
	return mod
end

local Air = require_sibling("air")
local Reinforce = require_sibling("reinforcements")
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
		_signal_handlers = {},
		last_error = nil,
		pending_restart = false,
		_microstep_depth = 0,
		auto_pause = {
			enabled = false,
			wave_start = true,
			new_enemy_type = true,
			leak_danger = true,
			leak_danger_nodes = LEAK_DEFAULTS.leak_danger_nodes,
			leak_critical_nodes = LEAK_DEFAULTS.leak_critical_nodes,
			leak_danger_eta = LEAK_DEFAULTS.leak_danger_eta,
			leak_critical_eta = LEAK_DEFAULTS.leak_critical_eta,
			max_run_seconds = 0, -- 0 disables simulation-clock timer auto-pause
			gold_threshold = 0, -- 0 disables gold-threshold auto-pause
			hero_low_hp = 0, -- (0, 1) fraction (e.g. 0.35); 0 disables
			hero_died = true, -- triggers when any non-clone hero transitions alive -> dead
			hero_ready = true, -- single-shot edge trigger: armed at hp<0.45, fires once at hp>=0.85
			hero_level_up = false, -- optional pause on hero level-up (event always logged)
			life_lost = true, -- triggers immediately on any life drop (including multi-life Boss)
			tower_blocked = true, -- edge-triggered when any built tower gets blocked (0 -> >0 or new blocker)
			tower_destroyed = true, -- triggers immediately when a Boss destroys a tower (never on player sell)
			next_wave_ready = true, -- edge-triggered once per wave (>1) when skull flag appears
			path_activated = true, -- edge-triggered when an inactive path activates mid-battle
			build_complete = false, -- edge-triggered when build_animation finishes into a tower
		},
		tracker = {
			battle_key = nil,
			last_wave_number = 0,
			last_lives = nil,
			last_outcome_reported = false,
			seen_enemy_types = {},
			leak_alert_tier = {},
			leak_tracks = {},
			hero_xp = {},
			hero_contact = {},
			hero_dead_state = {},
			hero_low_hp_alerted = {},
			hero_ready_armed = {},
			hero_idle_since = {},
			hero_last_level = {},
			hero_level_up_pending = nil,
			gold_threshold_armed = true,
			life_lost_pending = nil,
			tower_destroyed_pending = nil,
			blocked_towers = {},
			last_wave_ready_idx = 1,
			active_paths = nil,
			constructing_holders = {},
			run_start_tick_ts = nil,
			was_paused = true,
			last_auto_pause = nil,
		},
		event_log = {
			epoch = 0,
			first_seq = 1,
			acked_seq = 0,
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

	local function is_gui_hidden(g)
		if not g or type(g.game_gui) ~= "table" then
			return false
		end
		return g.game_gui.manual_gui_hide == true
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
		local log = M.event_log
		-- Retain unacknowledged events and a replay window in one bounded ring.
		if seq - log.first_seq >= EVENT_LOG_CAPACITY then
			if log.first_seq > log.acked_seq then
				log.dropped = log.dropped + 1
			end
			log.first_seq = log.first_seq + 1
		end
		log.items[(seq - 1) % EVENT_LOG_CAPACITY + 1] = entry
		return entry
	end

	local function clear_events()
		M.event_log.epoch = M.event_log.epoch + 1
		M.event_log.first_seq = 1
		M.event_log.acked_seq = 0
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
		if slot_idx ~= 3 then
			return false, "SLOT_3_REQUIRED", "Write blocked: only disposable Slot 3 permits gameplay writes"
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
		if (not opts.allow_gui_hidden) and is_gui_hidden(g) then
			return false, "GUI_HIDDEN", "Write blocked: Boss cutscene/hide-gui is active"
		end
		return true, nil, nil, g
	end

	-- Internal wakeups last one run segment. No queue or purchase authority
	-- persists here. Retain only which wakeups owned the observed stop.
	local function end_queue_wait()
		local wait = M.tracker.queue_wait
		if wait then
			M.auto_pause.gold_threshold = 0
			if wait.borrowed then M.auto_pause.build_complete = false end
			M.tracker.queue_wait = nil
		end
		return wait
	end

	-- Private watches only collect evidence. Python still owns every command.
	local Retreat, Orders = {}, {}

	function Orders.clear_watches()
		end_queue_wait()
		M.tracker.queue_stop, M.tracker.watch_failure = nil, nil
		M.tracker.retreat, M.tracker.reinforcements = nil, nil
	end

	function Orders.clear()
		Orders.scope = nil
		Orders.clear_watches()
	end

	function Orders.owned_by(client)
		-- The record itself distinguishes a direct nil client from no scope.
		return Orders.scope and Orders.scope.owner == client
	end

	function Orders.clear_owned(client)
		if not Orders.owned_by(client) then return end
		if Orders.scope.phase == "running" then
			-- A failure can precede EOF (e.g. encoding an unpause reply).
			-- Keep the running owner until EOF or a native stop. A foreign
			-- reconfiguration here would defeat disconnect protection.
			Orders.clear_watches()
			Orders.scope.failed = true
		else
			Orders.clear()
		end
	end

	function M.reset_tracker(reason)
		Orders.clear()
		for k, v in pairs(LEAK_DEFAULTS) do M.auto_pause[k] = v end
		M.tracker.battle_key = nil
		M.tracker.last_wave_number = 0
		M.tracker.last_lives = nil
		M.tracker.last_outcome_reported = false
		M.tracker.seen_enemy_types = {}
		M.tracker.leak_alert_tier = {}
		M.tracker.leak_tracks = {}
		M.tracker.hero_xp = {}
		M.tracker.hero_contact = {}
		M.tracker.hero_dead_state = {}
		M.tracker.hero_low_hp_alerted = {}
		M.tracker.hero_ready_armed = {}
		M.tracker.hero_idle_since = {}
		M.tracker.hero_last_level = {}
		M.tracker.hero_level_up_pending = nil
		M.tracker.gold_threshold_armed = true
		M.tracker.life_lost_pending = nil
		M.tracker.tower_destroyed_pending = nil
		M.tracker.blocked_towers = {}
		M.tracker.last_wave_ready_idx = 1
		M.tracker.active_paths = nil
		M.tracker.constructing_holders = {}
		M.tracker.run_start_tick_ts = nil
		M.tracker.was_paused = true
		M.tracker.last_auto_pause = nil
		M.tracker.other_pause_reasons = nil
		M._microstep_depth = 0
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

	function Orders.same_battle(scope, g)
		return is_in_active_battle(g) and scope.game == g and scope.store == g.store
			and scope.epoch == M.event_log.epoch and scope.key == make_battle_key(g.store)
	end

	function Orders.disconnect(client)
		if not Orders.owned_by(client) then return end
		local scope = Orders.scope
		Orders.clear()
		if scope.phase ~= "running" then return end
		local allowed, _, _, g = M.assert_write_allowed()
		if allowed and Orders.same_battle(scope, g) and not is_notification_open(g)
			and g.store.paused == false and get_active_slot_idx() == 3 then
			-- No synthetic stop reason, and never replace an existing alert.
			g.store.paused, M.tracker.was_paused = true, true
		end
	end

	-- Exists only from guard_purchase to the return of that synchronous handler.
	local purchase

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
			if Orders.stepping and not Orders.can_step(g, Orders.stepping, true) then
				return ticks, false
			end
			store.dt = dt
			store.ts = (finite_num(store.ts) or 0) + dt
			sim:do_tick()
			local safe = true
			if Orders.stepping then
				Orders.sample(g, true, true)
				safe = Orders.can_step(g, Orders.stepping, true)
			end
			-- A later, unrelated change must not cancel an unexplained debit or credit.
			if purchase and store.player_gold ~= purchase.balance then purchase.invalid = true end
			ticks = ticks + 1
			-- A completed debit/replacement can coincide with a veto. Keep
			-- that settlement, but never take the next tick for a pending one.
			if done_fn and done_fn() then
				return ticks, true
			end
			if not safe then return ticks, false end
		end
		return ticks, (done_fn == nil) or (done_fn() == true)
	end

	local function resolve_upgrade_price(entity_db, template_name)
		if not entity_db or type(entity_db.get_template) ~= "function" then
			return nil, template_name, nil, nil
		end
		local ok, tpl = pcall(entity_db.get_template, entity_db, template_name)
		if not ok or type(tpl) ~= "table" then
			return nil, template_name, nil, nil
		end
		local resolved = tpl
		local target_name = template_name
		if tpl.build_name then
			local ok2, built = pcall(entity_db.get_template, entity_db, tpl.build_name)
			if ok2 and type(built) == "table" then
				resolved = built
				target_name = tpl.build_name
			end
		end
		local price = (type(resolved.tower) == "table") and finite_num(resolved.tower.price) or nil
		local target_range = (type(resolved.attacks) == "table" and not resolved.attacks.hide_range)
			and finite_num(resolved.attacks.range) or nil
		local target_rally_range = (type(resolved.barrack) == "table")
			and finite_num(resolved.barrack.rally_range) or nil
		return price, target_name, target_range, target_rally_range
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

	local function evaluate_tower_rally_state(e, menu_items)
		local t = type(e.tower) == "table" and e.tower or {}
		local is_holder = (e.tower_holder ~= nil)
		local constructing = (t.type == "build_animation")
		local has_barrack = (type(e.barrack) == "table")
		local has_buy_soldier = false
		if type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "tw_buy_soldier" then
					has_buy_soldier = true
					break
				end
			end
		end

		local registered_soldiers = 0
		if has_barrack and type(e.barrack.soldiers) == "table" then
			for _, s in pairs(e.barrack.soldiers) do
				if type(s) == "table" then
					registered_soldiers = registered_soldiers + 1
				end
			end
		end

		local req_power = SUMMON_POWER_REQUIREMENTS[t.type]
		local req_power_level = 0
		if req_power ~= nil and type(e.powers) == "table" and type(e.powers[req_power]) == "table" then
			req_power_level = finite_num(e.powers[req_power].level) or 0
		end

		local can_rally = false
		if (not is_holder) and (not constructing) and has_barrack then
			if req_power ~= nil then
				can_rally = (req_power_level > 0)
			elseif has_buy_soldier then
				can_rally = (registered_soldiers > 0)
			else
				local max_s = finite_num(e.barrack.max_soldiers)
				can_rally = (max_s == nil or max_s > 0)
			end
		end
		return can_rally, req_power_level, has_buy_soldier, registered_soldiers
	end

	local function serialize_barrack_soldiers(e, store, req_power_level, has_buy_soldier, registered_soldiers)
		local b = e.barrack
		if type(b) ~= "table" then
			return nil
		end
		local ttype = type(e.tower) == "table" and e.tower.type or nil
		local total = 0
		if ttype == "druid" then
			total = req_power_level
		elseif SINGLE_SUMMON_TYPES[ttype] then
			total = 1
		elseif has_buy_soldier then
			total = registered_soldiers
		else
			total = finite_num(b.max_soldiers) or registered_soldiers
		end
		if total <= 0 then
			return nil
		end

		local alive = 0
		local min_hp_ratio = nil
		local min_respawn = nil
		local now_ts = finite_num(store.tick_ts) or 0
		local entities = type(store.entities) == "table" and store.entities or nil

		if type(b.soldiers) == "table" then
			for _, s in pairs(b.soldiers) do
				if type(s) == "table" then
					local in_world = (s.id == nil) or (entities == nil) or (entities[s.id] ~= nil)
					local se = (s.id ~= nil and entities ~= nil and entities[s.id]) or s
					local h = type(se.health) == "table" and se.health or nil
					local is_dead = (not in_world) or (h ~= nil and h.dead == true)
					if not is_dead then
						alive = alive + 1
						if h ~= nil then
							local hp = finite_num(h.hp)
							local hp_max = finite_num(h.hp_max)
							if hp ~= nil and hp_max ~= nil and hp_max > 0 then
								local ratio = math.max(0, math.min(1, hp / hp_max))
								if min_hp_ratio == nil or ratio < min_hp_ratio then
									min_hp_ratio = ratio
								end
							end
						end
					else
						local rem = nil
						if h ~= nil and h.dead == true then
							local del_after = finite_num(h.delete_after)
							if del_after == nil then
								local dts = finite_num(h.death_ts)
								local dlife = finite_num(h.dead_lifetime)
								if dts ~= nil and dlife ~= nil then
									del_after = dts + dlife
								end
							end
							if del_after ~= nil then
								rem = math.max(0, del_after - now_ts)
							end
						elseif not in_world then
							rem = 0
						end
						if rem ~= nil and (min_respawn == nil or rem < min_respawn) then
							min_respawn = rem
						end
					end
				end
			end
		end

		if alive < total and registered_soldiers < total and min_respawn == nil then
			min_respawn = 0
		end

		local out = {
			alive = alive,
			total = total,
			min_hp_ratio = (min_hp_ratio ~= nil and round2(min_hp_ratio)) or (alive == 0 and 0 or nil),
		}
		if not has_buy_soldier and alive < total and min_respawn ~= nil then
			out.next_respawn_sec = round2(min_respawn)
		end
		return out
	end

	local function collect_locked_towers_list(store)
		local out = {}
		local seen = {}
		local function add_from(tbl)
			if type(tbl) ~= "table" then
				return
			end
			for _, v in pairs(tbl) do
				if type(v) == "string" and #v > 0 and not seen[v] then
					seen[v] = true
					table.insert(out, v)
				end
			end
		end
		if type(store) == "table" then
			if type(store.level) == "table" then
				add_from(store.level.locked_towers)
			end
			add_from(store.locked_towers)
		end
		table.sort(out)
		return out
	end

	local function is_click_proxy_member(tower, mod)
		if type(tower) ~= "table" or type(tower.ui) ~= "table" or type(tower.ui.click_proxies) ~= "table" then
			return false, false
		end
		local has_table = true
		for _, p in pairs(tower.ui.click_proxies) do
			if p == mod or (type(p) == "table" and mod ~= nil and p.id ~= nil and p.id == mod.id) then
				return true, has_table
			end
		end
		return false, has_table
	end

	-- KR1 game_scripts.lua:5283-5337 keeps the proxy AND can_click during
	-- timed hold. Both timeout and a successful click eventually play remove.
	-- Remember only transitions seen during a legal click, never an entity ID.
	local click_releases = setmetatable({}, { __mode = "k" })

	local function blocker_animation(mod)
		local sprites = mod.render and mod.render.sprites
		return sprites and sprites[1] and sprites[1].name
	end

	local function is_modifier_releasing(mod, tower, phase)
		if not phase or blocker_animation(mod) ~= phase or not mod.modifier
			or mod.modifier.target_id ~= tower.id or tower.tower.block_count ~= 1 then
			return false
		end
		local present, has_proxies = is_click_proxy_member(tower, mod)
		return has_proxies and not present
	end

	local function is_modifier_clickable_on_tower(mod, tower)
		if type(mod) ~= "table" or type(mod.ui) ~= "table" or mod.ui.can_click ~= true then
			return false
		end
		if type(tower) ~= "table" or type(tower.tower) ~= "table" or tower.tower.blocked ~= true then
			return false
		end
		local in_proxies, has_proxies = is_click_proxy_member(tower, mod)
		if get_game_id() == "kr1" then
			if mod.template_name == "mod_veznan_tower" then
				return in_proxies and blocker_animation(mod) == "preHold"
			elseif mod.template_name == "mod_jt_tower" then
				-- The tower is already blocked during the initial delay before proxy registration.
				return in_proxies and blocker_animation(mod) ~= "end"
			end
		end
		if has_proxies then
			return in_proxies
		end
		return finite_num(mod.required_clicks) ~= nil
	end

	local function is_likely_tower_blocker_template(tname)
		if type(tname) ~= "string" then
			return false
		end
		local lc = string.lower(tname)
		return string.find(lc, "block", 1, true) ~= nil
			or string.find(lc, "tower_remove", 1, true) ~= nil
			or string.find(lc, "jt_tower", 1, true) ~= nil
			or string.find(lc, "veznan_tower", 1, true) ~= nil
			or string.find(lc, "blackburn_tower", 1, true) ~= nil
			or string.find(lc, "tentacle", 1, true) ~= nil
			or string.find(lc, "web", 1, true) ~= nil
			or string.find(lc, "freeze", 1, true) ~= nil
			or string.find(lc, "ainyl", 1, true) ~= nil
	end

	local function collect_tower_blockers(store)
		local by_tower = {}
		if type(store) ~= "table" or type(store.entities) ~= "table" then
			return by_tower
		end
		for _, m in pairs(store.entities) do
			if type(m) == "table" and type(m.modifier) == "table" and m.modifier.target_id ~= nil then
				local tid = m.modifier.target_id
				local tgt = store.entities[tid]
				if type(tgt) == "table" and type(tgt.tower) == "table" and tgt.tower.blocked == true then
					local list = by_tower[tid]
					if not list then
						list = {}
						by_tower[tid] = list
					end
					table.insert(list, m)
				end
			end
		end
		for _, list in pairs(by_tower) do
			table.sort(list, function(a, b)
				return (tonumber(a.id) or 0) < (tonumber(b.id) or 0)
			end)
		end
		return by_tower
	end

	local function build_tower_block_info(e, store, mods)
		local t = type(e.tower) == "table" and e.tower or {}
		if t.blocked ~= true then
			return nil, {}
		end
		local clickable_mods = {}
		local named_mods = {}
		local all_blockers = {}
		if type(mods) == "table" then
			for _, m in ipairs(mods) do
				if is_modifier_clickable_on_tower(m, e) then
					table.insert(clickable_mods, m)
					table.insert(all_blockers, m)
				elseif finite_num(m.required_clicks) ~= nil or is_likely_tower_blocker_template(m.template_name) then
					table.insert(named_mods, m)
					table.insert(all_blockers, m)
				end
			end
			if #all_blockers == 0 then
				all_blockers = mods
			end
		end
		local primary = clickable_mods[1] or named_mods[1] or all_blockers[1]
		local now_ts = finite_num(store.tick_ts) or 0
		local clickable = (#clickable_mods > 0)
		local id_set = {}
		for _, m in ipairs(all_blockers) do
			if m.id ~= nil then
				id_set[m.id] = true
			end
		end

		local rem_sec = nil
		if type(primary) == "table" and type(primary.modifier) == "table" then
			local m_ts = finite_num(primary.modifier.ts)
			local m_dur = finite_num(primary.modifier.duration)
			if m_ts ~= nil and m_dur ~= nil and m_dur > 0 then
				rem_sec = round2(math.max(0, (m_ts + m_dur) - now_ts))
			end
		end

		local info = {
			block_count = finite_num(t.block_count) or math.max(1, #all_blockers),
			clickable = clickable,
		}
		if type(primary) == "table" then
			info.blocker_id = primary.id
			info.template_name = primary.template_name
			if not clickable and #all_blockers == 1 and is_modifier_releasing(primary, e, click_releases[primary]) then
				info.releasing = true
			end
			local req_c = finite_num(primary.required_clicks)
			if req_c ~= nil then
				info.required_clicks = req_c
			end
			if rem_sec ~= nil then
				info.remaining_sec = rem_sec
			end
		end
		return info, id_set
	end

	local function count_barrack_soldiers(barrack)
		if type(barrack) ~= "table" or type(barrack.soldiers) ~= "table" then
			return 0
		end
		local cnt = 0
		for _, s in pairs(barrack.soldiers) do
			if type(s) == "table" then
				cnt = cnt + 1
			end
		end
		return cnt
	end

	local function menu_allows_sale(e, menu_items)
		if e.tower.can_be_sold == true and type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "tw_sell" then
					return true
				end
			end
		end
		return false
	end

	local function attack_pending(us)
		-- KR2 consumes new_pos only (game_scripts:4920–4932). KR3's
		-- non-targeted dragon consumes arg (19297–19306).
		return us.new_pos ~= nil or (us.ignore_point == true and us.arg ~= nil)
	end

	-- Shared by tw_point observation, execution and receipts. Both native
	-- coroutines consume new_pos and reset ts before they clear allowed.
	local function point_status(e, now)
		local us = e.user_selection
		local ray = e.powers and e.powers.ray
		local atk = e.attacks and e.attacks.list and e.attacks.list[1]
		local total = atk and finite_num(atk.cooldown)
		local ts = atk and finite_num(atk.ts)
		local remaining = total and ts and total - (now - ts)
		local reason
		if e.tower.blocked then
			reason = "TOWER_BLOCKED"
		elseif not us or (e.tower.type == "sunray" and type(us.can_select_point_fn) ~= "function") then
			reason = "ACTION_UNAVAILABLE"
		elseif ray and (finite_num(ray.level) or 0) <= 0 then
			reason = "POWER_LOCKED"
		elseif us.new_pos ~= nil then
			reason = "TOWER_BUSY"
		elseif us.allowed ~= true or (remaining and remaining > 0) then
			reason = "ON_COOLDOWN"
		elseif e.tower.type == "sunray" then
			-- KR1 game_scripts:942-972. Upgrading an already charged ray
			-- retains allowed through the reset tick and ready_start animation.
			-- The reset tick has exactly zero remaining, up to roundoff.
			if (ray and ray.changed) or (remaining and remaining >= -1e-8) then
				reason = "ON_COOLDOWN"
			else
				for _, sprite in ipairs(e.render and e.render.sprites or {}) do
					if sprite.group == "tower" and sprite.name == "ready_start" then
						reason = "ON_COOLDOWN"
						break
					end
				end
			end
		end
		return reason, total, remaining
	end

	local function serialize_tower(e, store, blockers_by_tower)
		local tower_menus = safe_require("data.tower_menus_data")
		local entity_db = safe_require("entity_db")
		local gold = finite_num(store.player_gold) or 0
		local now_ts = finite_num(store.tick_ts) or 0

		local t = e.tower
		local is_holder = (e.tower_holder ~= nil)
		local holder_tbl = (type(e.tower_holder) == "table") and e.tower_holder or nil
		local constructing = (t.type == "build_animation")
		local tower_is_blocked = (t.blocked == true)
		local build_options = {}
		local upgrade_options = {}
		local power_options = {}
		local special_options = {}

		local menu_items = nil
		if type(tower_menus) == "table" and t.type ~= nil and t.level ~= nil then
			local by_type = tower_menus[t.type]
			menu_items = (type(by_type) == "table") and by_type[t.level] or nil
			if type(menu_items) == "table" then
				for _, item in ipairs(menu_items) do
					if type(item) == "table" then
						local act = item.action
						local arg = item.action_arg
						if act == "tw_upgrade" and type(arg) == "string" then
							local price, target_name, target_range, target_rally_range = resolve_upgrade_price(entity_db, arg)
							local is_locked = is_tower_locked(store, arg, target_name)
							if not is_locked then
								local db = entity_db and entity_db.entities
								local opt = {
									action = act,
									template = arg,
									target_template = target_name or arg,
									can_hit_air = Air.tower(db and db[target_name or arg], db),
									price = price,
									affordable = (not tower_is_blocked and price ~= nil and gold >= price) or false,
									place = item.place,
								}
								if target_range ~= nil then
									opt.range = target_range
								end
								if target_rally_range ~= nil then
									opt.rally_range = target_rally_range
								end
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
									affordable = (not tower_is_blocked and not maxed and price ~= nil and gold >= price) or false,
									place = item.place,
								})
							end
						elseif act == "tw_buy_soldier" and type(arg) == "string" then
							local price = nil
							if entity_db and type(entity_db.get_template) == "function" then
								local ok_s, stpl = pcall(entity_db.get_template, entity_db, arg)
								if ok_s and type(stpl) == "table" and type(stpl.unit) == "table" then
									price = finite_num(stpl.unit.price)
								end
							end
							local b = type(e.barrack) == "table" and e.barrack or nil
							local cur_s = count_barrack_soldiers(b)
							local max_s = (b and finite_num(b.max_soldiers)) or 0
							local busy = (b ~= nil and b.unit_bought ~= nil)
							local reason = nil
							if tower_is_blocked then
								reason = "TOWER_BLOCKED"
							elseif b == nil then
								reason = "ACTION_UNAVAILABLE"
							elseif busy then
								reason = "TOWER_BUSY"
							elseif max_s > 0 and cur_s >= max_s then
								reason = "BARRACK_FULL"
							elseif price ~= nil and gold < price then
								reason = "INSUFFICIENT_GOLD"
							end
							local ready = (reason == nil or reason == "INSUFFICIENT_GOLD")
							table.insert(special_options, {
								action = "buy_tower_soldier",
								menu_action = act,
								soldier = arg,
								price = price,
								soldiers_current = cur_s,
								soldiers_max = max_s,
								ready = ready,
								affordable = (reason == nil and price ~= nil),
								reason = reason,
								place = item.place,
							})
						elseif act == "tw_buy_attack" then
							local arg_idx = tonumber(arg)
							local atk = (arg_idx ~= nil and type(e.attacks) == "table" and type(e.attacks.list) == "table")
								and e.attacks.list[arg_idx] or nil
							local price = (type(atk) == "table") and finite_num(atk.price) or nil
							local us = type(e.user_selection) == "table" and e.user_selection or nil
							local needs_point = not (us ~= nil and us.ignore_point == true)
							local can_select = not (type(e.ui) == "table" and e.ui.can_select == false)
							local cd_total = (type(atk) == "table") and finite_num(atk.cooldown) or nil
							local cd_rem = nil
							if cd_total ~= nil and cd_total > 0 and type(atk) == "table" then
								local ts = finite_num(atk.ts)
								if ts ~= nil then
									cd_rem = math.max(0, cd_total - (now_ts - ts))
								else
									cd_rem = 0
								end
							end
							local reason = nil
							if tower_is_blocked then
								reason = "TOWER_BLOCKED"
							elseif us == nil or type(atk) ~= "table" then
								reason = "ACTION_UNAVAILABLE"
							elseif (not can_select) or attack_pending(us) then
								reason = "TOWER_BUSY"
							elseif cd_rem ~= nil and cd_rem > 0.05 then
								reason = "ON_COOLDOWN"
							elseif price ~= nil and gold < price then
								reason = "INSUFFICIENT_GOLD"
							end
							local ready = (reason == nil or reason == "INSUFFICIENT_GOLD")
							local sopt = {
								action = "buy_tower_attack",
								menu_action = act,
								can_hit_air = Air.shot(atk, entity_db and entity_db.entities),
								attack_index = arg_idx,
								price = price,
								needs_point = needs_point,
								ready = ready,
								affordable = (reason == nil and price ~= nil),
								reason = reason,
								place = item.place,
							}
							if cd_rem ~= nil and cd_rem > 0.05 then
								sopt.cooldown_remaining = round2(cd_rem)
							end
							if cd_total ~= nil and cd_total > 0 then
								sopt.cooldown_total = round2(cd_total)
							end
							table.insert(special_options, sopt)
						elseif act == "tw_point" then
							local us = type(e.user_selection) == "table" and e.user_selection or nil
							local needs_point = not (us ~= nil and us.ignore_point == true)
							local reason, cd_total, cd_rem = point_status(e, now_ts)
							local sopt = {
								action = "point_tower",
								menu_action = act,
								can_hit_air = Air.shot(e.attacks and e.attacks.list and e.attacks.list[1],
									entity_db and entity_db.entities),
								needs_point = needs_point,
								ready = (reason == nil),
								reason = reason,
								place = item.place,
							}
							if t.type == "sunray" then sopt.price = 0 end
							if reason == "ON_COOLDOWN" and cd_rem ~= nil and cd_rem > 0.05 then
								sopt.cooldown_remaining = round2(cd_rem)
							end
							if reason ~= "POWER_LOCKED" and cd_total ~= nil and cd_total > 0 then
								sopt.cooldown_total = round2(cd_total)
							end
							table.insert(special_options, sopt)
						end
					end
				end
			end
		end

		local can_rally, req_power_level, has_buy_soldier, registered_soldiers = evaluate_tower_rally_state(e, menu_items)
		local soldiers_summary = nil
		if can_rally then
			soldiers_summary = serialize_barrack_soldiers(e, store, req_power_level, has_buy_soldier, registered_soldiers)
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

		local spent = finite_num(t.spent) or 0
		local can_be_sold = menu_allows_sale(e, menu_items)
		local refund_gold = nil
		if can_be_sold and (not is_holder) and (not constructing) then
			if (finite_num(store.wave_group_number) or 0) == 0 then
				refund_gold = spent
			else
				local rf = finite_num(t.refund_factor) or 0.6
				refund_gold = math.floor(spent * rf + 0.5)
			end
		end

		local block_info = nil
		if tower_is_blocked and not is_holder then
			local mods = (type(blockers_by_tower) == "table") and blockers_by_tower[e.id] or nil
			if mods == nil and blockers_by_tower == nil then
				local fresh_map = collect_tower_blockers(store)
				mods = fresh_map[e.id]
			end
			block_info = build_tower_block_info(e, store, mods)
		end

		local out = {
			id = e.id,
			holder_id = t.holder_id,
			template_name = e.template_name,
			type = t.type,
			level = finite_num(t.level),
			is_holder = is_holder,
			constructing = constructing,
			build_name = constructing and e.build_name or nil,
			blocked = tower_is_blocked or (holder_tbl ~= nil and holder_tbl.blocked == true) or false,
			pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil,
			spent = spent,
			refund_gold = refund_gold,
			can_be_sold = can_be_sold,
			can_rally = can_rally,
			soldiers = soldiers_summary,
			attack_range = attack_range,
			can_hit_air = Air.tower(e, entity_db and entity_db.entities),
			range_offset = range_offset,
			rally_range = rally_range,
			rally_pos = rally_pos,
			build_options = build_options,
			upgrade_options = upgrade_options,
			power_options = power_options,
		}
		if block_info ~= nil then
			out.block_info = block_info
		end
		-- Native exceptions to tpos(tower) in game_scripts. KR2 L2238
		-- targets from the deployed mech. KR3 L1626/L18999 hide their range.
		if t.type == "mecha" and e.barrack and e.barrack.soldiers then
			local mech = e.barrack.soldiers[1]
			local attack = mech and mech.attacks and mech.attacks.list and mech.attacks.list[1]
			if attack and mech.pos and store.entities[mech.id] then
				out.fire_origin = { x=mech.pos.x, y=mech.pos.y, range=attack.max_range }
			end
		elseif (t.type == "bastion" or t.type == "pixie") and e.attacks then
			local origin = t.type == "bastion" and t.default_rally_pos or e.pos
			if origin then out.fire_origin = { x=origin.x, y=origin.y, range=e.attacks.range } end
		end
		if #special_options > 0 then
			out.special_options = special_options
			if t.type == "sunray" then out.manual_target = "enemy" end
		end
		if is_holder and t.type ~= "holder" and (#build_options > 0 or #upgrade_options > 0 or e.unfreeze_upgrade_to) then
			out.special_holder = true
		end
		return out
	end

	local function collect_towers(store, detail)
		local towers = {}
		if type(store.entities) ~= "table" then
			return towers
		end
		local blockers_by_tower = collect_tower_blockers(store)
		for _, e in pairs(store.entities) do
			if type(e) == "table" and type(e.tower) == "table" then
				local tower = serialize_tower(e, store, blockers_by_tower)
				if detail then detail(tower, e) end
				table.insert(towers, tower)
			end
		end
		table.sort(towers, function(a, b)
			return (tonumber(a.holder_id) or tonumber(a.id) or 0) < (tonumber(b.holder_id) or tonumber(b.id) or 0)
		end)
		return towers
	end

	-- Strict allowlist classifier for tactical clickable entities (verified from KR1/KR2/KR3 bytecode).
	-- Never matches normal towers, heroes, soldiers, normal enemies, or cosmetic Easter-egg decals.
	local function classify_interactable(e, store)
		if type(e) ~= "table" or e.id == nil then
			return nil
		end
		if type(e.ui) ~= "table" or e.ui.can_click ~= true then
			return nil
		end
		-- Hard exclusions: non-interactable core actors & cosmetic Easter-egg decals
		if e.tower ~= nil or e.tower_holder ~= nil or e.hero ~= nil or e.soldier ~= nil then
			return nil
		end
		if e.delayed_play ~= nil or e.click_play ~= nil then
			return nil
		end

		local pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil
		local now_ts = finite_num(store.tick_ts) or 0
		local cur_wave = finite_num(store.wave_group_number) or 0
		local tname = type(e.template_name) == "string" and e.template_name or ""

		-- 1. Click-to-unblock tower modifiers (KR1 mod_jt_tower, mod_veznan_tower)
		if type(e.modifier) == "table" and e.modifier.target_id ~= nil then
			local tgt = type(store.entities) == "table" and store.entities[e.modifier.target_id] or nil
			if is_modifier_clickable_on_tower(e, tgt) then
				local entry = {
					id = e.id,
					template_name = e.template_name,
					kind = "tower_unblock",
					ready = true,
					target_tower_id = tgt.id,
					target_holder_id = tgt.tower.holder_id,
					pos = pos or (type(tgt.pos) == "table" and { x = round2(tgt.pos.x), y = round2(tgt.pos.y) } or nil),
				}
				local req_c = finite_num(e.required_clicks)
				if req_c ~= nil then
					entry.required_clicks = req_c
				end
				return entry
			end
			return nil
		end

		-- 2. Interruptible bosses & click-kill enemies (KR3 enemy_mactans, KR1 eb_jt dying, KR1 enemy_sheep)
		-- The KR3 interrupt entity has ui, but neither enemy nor health.
		if tname == "enemy_mactans" and e.ui.clicked ~= true then
			return { id = e.id, template_name = tname, kind = "boss_interrupt", ready = true, pos = pos }
		end
		if e.enemy ~= nil then
			local dead = (type(e.health) == "table" and e.health.dead == true)
			if tname == "eb_jt" and e.dying == true and e.ui.clicked ~= true then
				return {
					id = e.id,
					template_name = e.template_name,
					kind = "boss_interrupt",
					ready = true,
					pos = pos,
				}
			end
			local ctd = finite_num(e.clicks_to_destroy)
			if ctd ~= nil and not dead then
				return {
					id = e.id,
					template_name = e.template_name,
					kind = "click_enemy",
					ready = true,
					required_clicks = ctd,
					pos = pos,
				}
			end
			return nil
		end

		-- 3. KR3 clickable plants & arcane crystal (note: crystal_unstable lacks ui and is excluded by Gate 1)
		local is_plant = (type(e.plant) == "table")
		local is_crystal = (type(e.crystal) == "table" or tname == "crystal_arcane")
		if is_plant or is_crystal then
			if is_plant and e.plant.blocked == true then
				return nil
			end
			local wave_ok = (cur_wave >= 1) or (e.force_ready == true)
			local sprite_name = (type(e.render) == "table" and type(e.render.sprites) == "table"
				and type(e.render.sprites[1]) == "table" and type(e.render.sprites[1].name) == "string")
				and e.render.sprites[1].name or nil
			local cd_rem = nil
			local atk = (type(e.custom_attack) == "table" and e.custom_attack)
				or (type(e.attacks) == "table" and type(e.attacks.list) == "table" and e.attacks.list[1])
				or nil
			if type(atk) == "table" then
				local cd_total = finite_num(atk.cooldown)
				local ts = finite_num(atk.ts)
				if cd_total ~= nil and cd_total > 0 and ts ~= nil then
					cd_rem = math.max(0, cd_total - (now_ts - ts))
				end
			end
			local ready = wave_ok
			if ready and sprite_name ~= nil then
				ready = (sprite_name == "idle" or sprite_name == "ready")
			elseif ready and cd_rem ~= nil then
				ready = (cd_rem <= 0.05)
			end
			if e.ui.clicked == true then
				ready = false
			end
			local entry = {
				id = e.id,
				template_name = e.template_name,
				kind = "map_mechanic",
				ready = ready,
				pos = pos,
			}
			if (not ready) and cd_rem ~= nil and cd_rem > 0.05 then
				entry.cooldown_remaining = round2(cd_rem)
			end
			return entry
		end

		-- 4. KR2 dragon gold steal button (P#151) & L11 puzzle buttons
		if tname == "button_steal_dragon_gold" then
			if e.already_stolen == true then
				return nil
			end
			local ready = (e.dragon == nil or e.dragon.can_steal_gold == true) and (e.ui.clicked ~= true)
			return {
				id = e.id,
				template_name = e.template_name,
				kind = "map_mechanic",
				ready = ready,
				pos = pos,
			}
		end
		if string.match(tname, "^indiana_puzzle_button_[abc]$") then
			return {
				id = e.id,
				template_name = e.template_name,
				kind = "map_mechanic",
				ready = (e.ui.clicked ~= true),
				pos = pos,
			}
		end

		return nil
	end

	local function collect_interactables(store)
		if type(store) ~= "table" or type(store.entities) ~= "table" then
			return nil
		end
		local items = {}
		for _, e in pairs(store.entities) do
			local info = classify_interactable(e, store)
			if info ~= nil then
				table.insert(items, info)
			end
		end
		if #items == 0 then
			return nil
		end
		table.sort(items, function(a, b)
			if a.kind ~= b.kind then
				return a.kind < b.kind
			end
			return (tonumber(a.id) or 0) < (tonumber(b.id) or 0)
		end)
		return items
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

	local function is_hero_clone(h)
		if type(h) ~= "table" then
			return false
		end
		return (type(h.clone) == "table") or (h.template_name == "hero_durax_clone")
	end

	local function collect_hero_entities(g)
		local store = g.store
		local hero_entities = {}
		local seen = {}

		-- Always union game_gui:list_heroes() AND store.entities (e.hero ~= nil).
		-- Verified: game_gui:list_heroes() only scans pending_inserts / registered GUI heroes,
		-- missing runtime-spawned hero clones like KR3 hero_durax_clone in store.entities.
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

		if type(store) == "table" and type(store.entities) == "table" then
			for _, e in pairs(store.entities) do
				if type(e) == "table" and e.hero ~= nil and e.id ~= nil and not seen[e.id] then
					seen[e.id] = true
					table.insert(hero_entities, e)
				end
			end
		end

		-- Sort primary heroes before clones, then by numeric entity id for deterministic indexing.
		table.sort(hero_entities, function(a, b)
			local ac = is_hero_clone(a)
			local bc = is_hero_clone(b)
			if ac ~= bc then
				return not ac
			end
			return (tonumber(a.id) or 0) < (tonumber(b.id) or 0)
		end)
		return hero_entities
	end

	local function get_primary_gui_hero(g)
		-- Power3Button.fire consumes the button before checking heroes[1]
		-- (game_gui.lua:2090-2093). A hero in the store alone cannot cast.
		local gui = g.game_gui
		local first = type(gui.heroes) == "table" and gui.heroes[1]
		if type(first) ~= "table" or first.hero_id == nil then return nil end
		if type(gui.entity_by_id) == "function" then
			local ok, he = pcall(gui.entity_by_id, gui, first.hero_id)
			if ok and type(he) == "table" then return he end
		elseif type(g.store.entities) == "table" then
			return g.store.entities[first.hero_id]
		end
		return nil
	end

	local function norm_skill_key(s)
		if type(s) ~= "string" then
			return ""
		end
		return string.gsub(string.lower(s), "_", "")
	end

	local function skill_key_matches(sname, cand)
		local a = norm_skill_key(sname)
		local b = norm_skill_key(cand)
		if #a == 0 or #b == 0 then
			return false
		end
		if a == b then
			return true
		end
		if #a >= 5 and #b >= 5 then
			if string.sub(a, 1, #b) == b or string.sub(b, 1, #a) == a then
				return true
			end
		end
		-- Handles Ironhide's KR3 typo `crystallites` vs `cristallites`
		if #a == #b and #a >= 8 and string.sub(a, 1, 2) == string.sub(b, 1, 2)
			and string.sub(a, -5) == string.sub(b, -5) then
			return true
		end
		-- Generic underscore-delimited word matching (e.g. `tar` <-> `bomb_tar_bolin`,
		-- `mines` <-> `bomb_mine_bolin`, `tower_buff` <-> `buff_towers`/`mod_denas_tower`)
		local function split_words(raw)
			local words = {}
			if type(raw) ~= "string" then
				return words
			end
			-- Split camelCase and underscores into lowercase singularized stems
			local spaced = string.gsub(raw, "([a-z])([A-Z])", "%1_%2")
			for w in string.gmatch(string.lower(spaced), "[a-z0-9]+") do
				if #w >= 3 and w ~= "mod" and w ~= "bomb" and w ~= "aura" and w ~= "bullet"
					and w ~= "soldier" and w ~= "hero" and w ~= "shoot" and w ~= "attack" then
					local stem = (#w >= 4 and string.sub(w, -1) == "s") and string.sub(w, 1, -2) or w
					words[stem] = true
				end
			end
			return words
		end
		local wa = split_words(sname)
		local wb = split_words(cand)
		local overlap = 0
		local a_cnt = 0
		for w, _ in pairs(wa) do
			a_cnt = a_cnt + 1
			if wb[w] then
				overlap = overlap + 1
			end
		end
		if a_cnt > 0 and overlap > 0 then
			-- Require full match for 1-word skills (e.g. `tar`, `mines`) or >=2 shared words (e.g. `tower_buff` <-> `buff_towers`)
			if a_cnt == 1 or overlap >= 2 then
				return true
			end
		end
		return false
	end

	local function truncate_utf8(s, max_chars)
		local chars = 0
		local i = 1
		local len = #s
		while i <= len do
			local b = string.byte(s, i)
			local step = (b >= 240 and 4) or (b >= 224 and 3) or (b >= 192 and 2) or 1
			chars = chars + 1
			if chars > max_chars then
				return string.sub(s, 1, i - 1) .. "..."
			end
			i = i + step
		end
		return s
	end

	local function clean_desc_text(raw, max_chars)
		if type(raw) ~= "string" or #raw == 0 then
			return nil
		end
		local s = string.gsub(raw, "[\r\n\t]+", " ")
		s = string.gsub(s, "%%%%", "%%")
		s = string.gsub(s, "%%[sdif]", "")
		s = string.gsub(s, "%s+", " ")
		s = string.gsub(s, "^%s+", "")
		s = string.gsub(s, "%s+$", "")
		if #s == 0 then
			return nil
		end
		return truncate_utf8(s, max_chars or 110)
	end

	local function lookup_i18n_msg(key)
		if type(key) ~= "string" or #key == 0 then
			return nil
		end
		local i18n = safe_require("i18n")
		if type(i18n) ~= "table" or type(i18n.msgs) ~= "table" then
			return nil
		end
		local cur_loc = i18n.current_locale
		if cur_loc and type(i18n.msgs[cur_loc]) == "table" and type(i18n.msgs[cur_loc][key]) == "string" then
			return i18n.msgs[cur_loc][key]
		end
		local def_loc = i18n.default_locale or "en"
		if type(i18n.msgs[def_loc]) == "table" and type(i18n.msgs[def_loc][key]) == "string" then
			return i18n.msgs[def_loc][key]
		end
		if type(i18n.msgs.en) == "table" and type(i18n.msgs.en[key]) == "string" then
			return i18n.msgs.en[key]
		end
		return nil
	end

	local function pick_level_val(v, eff_lv)
		if type(v) == "number" then
			return finite_num(v)
		end
		if type(v) ~= "table" then
			return nil
		end
		local direct = finite_num(v[eff_lv])
		if direct ~= nil then
			return direct
		end
		if eff_lv == 0 then
			local z = finite_num(v[0])
			if z ~= nil then
				return z
			end
		end
		local clamped = math.max(1, eff_lv)
		local cval = finite_num(v[clamped])
		if cval ~= nil then
			return cval
		end
		return finite_num(v[1])
	end

	local function get_entity_template_safe(entity_db, name)
		if not entity_db or type(name) ~= "string" or #name == 0 then
			return nil
		end
		if type(entity_db.get_template) == "function" then
			local ok, tpl = pcall(entity_db.get_template, entity_db, name)
			if ok and type(tpl) == "table" then
				return tpl
			end
		end
		if type(entity_db.entities) == "table" and type(entity_db.entities[name]) == "table" then
			return entity_db.entities[name]
		end
		return nil
	end

	local function resolve_hero_progression(h, clone_flag)
		local gs = safe_require("game_settings")
		local mode = "persistent"
		if type(gs) == "table" and gs.hero_xp_ephemeral ~= nil then
			mode = (gs.hero_xp_ephemeral == true) and "stage_reset" or "persistent"
		elseif type(h.hero) == "table" and type(h.hero.skills) == "table" then
			for _, sk in pairs(h.hero.skills) do
				if type(sk) == "table" and type(sk.xp_level_steps) == "table" then
					mode = "stage_reset"
					break
				end
			end
		end

		local thresholds = (type(gs) == "table" and type(gs.hero_xp_thresholds) == "table") and gs.hero_xp_thresholds or nil
		local lv = (type(h.hero) == "table" and finite_num(h.hero.level)) or 1
		local has_skills = false
		if type(h.hero) == "table" and type(h.hero.skills) == "table" then
			for _, _ in pairs(h.hero.skills) do
				has_skills = true
				break
			end
		end
		local is_fixed_npc = (not clone_flag) and (not has_skills)
			and (type(h.hero) ~= "table" or (h.hero.fn_level_up == nil and h.hero.level_stats == nil and h.hero.xp == nil))
		local max_lv = (thresholds ~= nil and #thresholds > 0) and (#thresholds + 1) or 10
		if is_fixed_npc then
			max_lv = lv
		end
		local can_level = (not clone_flag) and (not is_fixed_npc) and (lv < max_lv)

		local xp_pct = nil
		if can_level and type(h.hero) == "table" and thresholds ~= nil then
			local xp = finite_num(h.hero.xp)
			if xp ~= nil then
				local prev_t = (lv > 1) and (finite_num(thresholds[lv - 1]) or 0) or 0
				local next_t = finite_num(thresholds[lv])
				if next_t ~= nil and next_t > prev_t then
					local ratio = math.max(0, math.min(1, (xp - prev_t) / (next_t - prev_t)))
					xp_pct = math.floor(ratio * 100 + 0.5)
				end
			end
		end

		local out = {
			mode = mode,
			lv = lv,
			max_lv = max_lv,
			can_level_in_stage = can_level,
		}
		if xp_pct ~= nil then
			out.xp_pct = xp_pct
		end
		return out
	end

	local function build_hero_combat_profile(h, lv, clone_flag)
		local entity_db = safe_require("entity_db")
		local f_flying = finite_num(rawget(_G, "F_FLYING")) or 128

		local profile = {}
		if type(h.health) == "table" then
			local hp_max = round2(h.health.hp_max)
			if hp_max ~= nil then
				profile.hp_max = hp_max
			end
			profile.armor = round2(h.health.armor) or 0
			profile.magic_armor = round2(h.health.magic_armor) or 0
			if not clone_flag then
				local resp = round2(h.health.dead_lifetime)
				if resp ~= nil and resp > 0 then
					profile.respawn_sec = resp
				end
			end
		end

		-- Basic melee average damage (prefer basic attack without xp_from_skill)
		local melee_avg = nil
		if type(h.melee) == "table" and type(h.melee.attacks) == "table" then
			local fallback_avg = nil
			for _, a in ipairs(h.melee.attacks) do
				if type(a) == "table" and not a.disabled then
					local dmax = finite_num(a.damage_max)
					local dmin = finite_num(a.damage_min) or dmax
					if dmax ~= nil and dmax > 0 then
						local avg = round2(((dmin or dmax) + dmax) / 2)
						if a.xp_from_skill == nil then
							melee_avg = avg
							break
						elseif fallback_avg == nil then
							fallback_avg = avg
						end
					end
				end
			end
			if melee_avg == nil then
				melee_avg = fallback_avg
			end
		end
		if melee_avg ~= nil and melee_avg > 0 then
			profile.melee_dmg_avg = melee_avg
		end

		-- Basic ranged average damage & range (supports ranged.attacks + KR1 Bolin timed basic shot
		-- + level_stats.ranged_damage_min/max fallback for ray heroes like Wizard & Phoenix)
		local ranged_atk = nil
		-- Some unlockable projectiles have no xp_from_skill (e.g. KR2 boulders).
		-- Do not turn a melee hero into a ranged one when such a skill unlocks.
		local base = entity_db and entity_db.entities and entity_db.entities[h.template_name]
		local basic = base and base.ranged and base.ranged.attacks
		if type(h.ranged) == "table" and type(h.ranged.attacks) == "table" then
			for i, a in ipairs(h.ranged.attacks) do
				if type(a) == "table" and not a.disabled and not a.xp_from_skill
					and not (basic and basic[i] and basic[i].disabled) then
					local mr = finite_num(a.max_range)
					if mr ~= nil and mr > 0 and type(a.bullet) == "string" and #a.bullet > 0 then
						ranged_atk = a
						break
					end
				end
			end
		end
		if ranged_atk == nil and type(h.timed_attacks) == "table" and type(h.timed_attacks.list) == "table" then
			local timed = base and base.timed_attacks and base.timed_attacks.list
			for i, a in ipairs(h.timed_attacks.list) do
				if type(a) == "table" and not a.disabled and not a.xp_from_skill
					and not (timed and timed[i] and timed[i].disabled) then
					local mr = finite_num(a.max_range)
					local cd = finite_num(a.cooldown)
					if mr ~= nil and mr > 0 and type(a.bullet) == "string" and #a.bullet > 0
						and (a.animation == "shoot" or (cd ~= nil and cd <= 3.0)) then
						ranged_atk = a
						break
					end
				end
			end
		end

		if ranged_atk ~= nil then
			local r_range = round2(ranged_atk.max_range)
			if r_range ~= nil and r_range > 0 then
				profile.ranged_range = r_range
				if (finite_num(ranged_atk.min_range) or 0) > 0 then
					profile.ranged_min_range = round2(ranged_atk.min_range)
				end
			end
			local btpl = get_entity_template_safe(entity_db, ranged_atk.bullet)
			local rmin = btpl and type(btpl.bullet) == "table" and finite_num(btpl.bullet.damage_min) or nil
			local rmax = btpl and type(btpl.bullet) == "table" and finite_num(btpl.bullet.damage_max) or nil
			if (rmax == nil or rmax <= 0) and type(h.hero) == "table" and type(h.hero.level_stats) == "table" then
				local ls = h.hero.level_stats
				rmin = pick_level_val(ls.ranged_damage_min, lv)
				rmax = pick_level_val(ls.ranged_damage_max, lv)
			end
			if rmax ~= nil and rmax > 0 then
				profile.ranged_dmg_avg = round2(((rmin or rmax) + rmax) / 2)
			end
		end

		profile.can_hit_air = Air.unit(h, entity_db and entity_db.entities)
		if type(h.motion) == "table" then
			local spd = round2(h.motion.max_speed)
			if spd ~= nil and spd > 0 then
				profile.move_speed = spd
			end
		end
		if type(h.vis) == "table" and type(h.vis.flags) == "number" and bit.band(h.vis.flags, f_flying) ~= 0 then
			profile.is_flying = true
		end
		if type(h.teleport) == "table" and not h.teleport.disabled then
			profile.can_teleport = true
			profile.teleport_min_distance = finite_num(h.teleport.min_distance)
			profile.teleport_delay = finite_num(h.teleport.delay)
			-- Use the loaded game's actual frames (including pre-roll). No guessed
			-- duration when the animation database isn't ready.
			local db = package.loaded["klove.animation_db"]
			local sprite = h.render and h.render.sprites and h.render.sprites[1]
			local names = h.teleport.animations
			if type(db) == "table" and db.db and sprite and sprite.prefix
				and type(names) == "table" and names[1] and names[2] then
				local prefix = sprite.prefix .. "_"
				local exit, enter = prefix .. names[1], prefix .. names[2]
				if db:has_animation(exit) and db:has_animation(enter) then
					profile.teleport_anim_sec = round2(db:duration(exit) + db:duration(enter))
				end
			end
		end

		return profile
	end

	local function has_alive_enemies(store)
		if type(store) ~= "table" or type(store.entities) ~= "table" then
			return false
		end
		for _, e in pairs(store.entities) do
			if type(e) == "table" and e.enemy ~= nil then
				if not (type(e.health) == "table" and e.health.dead == true)
					and not (e.count_group and e.count_group.in_limbo) then
					return true
				end
			end
		end
		return false
	end

	-- Simulation time only. Ineligible frames break the streak, including gaps
	-- between waves. Multiple reads on a frozen frame cannot advance the clock.
	local function xp_gap(g, h, active, now)
		local hero = h.hero
		local xp = hero and finite_num(hero.xp)
		local prev = M.tracker.hero_xp[h.id]
		if not xp or not active or is_gui_hidden(g) or not is_in_active_battle(g)
			or (h.health and h.health.dead) or not resolve_hero_progression(h, false).can_level_in_stage then
			M.tracker.hero_xp[h.id] = nil
			return nil
		end
		if not prev or xp ~= prev.xp or hero.level ~= prev.level or now < prev.since then
			prev = { xp = xp, level = hero.level, since = now }
			M.tracker.hero_xp[h.id] = prev
		end
		if now - prev.since >= 12 then return math.floor(now - prev.since) end
	end

	-- An active animation is not necessarily an attack. Casts with neither an
	-- offensive payload nor an enemy target (e.g. summoning a soldier) give no
	-- contact evidence. Do not infer hostility from visibility flags or XP.
	local function cast_evidence(h, anim)
		if anim:find("^attack") or anim:find("^shoot") or anim:find("^ranged") then return "attack" end
		for _, a in ipairs(h.timed_attacks and h.timed_attacks.list or {}) do
			if not a.disabled and type(a.animation) == "string" and anim == string.lower(a.animation) then
				if a.bullet or a.damage_radius or a.damage_type or a.type == "area" then return "attack" end
				-- Alric's sand warriors require an enemy within range_nodes.
				if a.type == "spawn" and (finite_num(a.range_nodes) or 0) > 0 then return "attack" end
				local entity_db = safe_require("entity_db")
				if a.mod then
					local mod = get_entity_template_safe(entity_db, a.mod)
					if mod and (mod.armor_reduction or mod.magic_armor_reduction
						or (finite_num(mod.inflicted_damage_factor) or 1) < 1) then return "attack" end
					return "support"
				end
				local child = get_entity_template_safe(entity_db, a.entity)
				if child and not child.soldier and a.max_range then return "attack" end
			end
		end
	end

	-- The state describes what the hero is doing. Evidence describes direct
	-- enemy contact independently of movement, support and skill XP.
	-- Uses short capped attack-fire window (<= 2.5s basic, <= 1.2s long-CD skill) so ranged heroes
	-- between basic shots stay `engaged` while 15-30s skill cooldowns never mask `idle`.
	local function classify_hero_state(h, store, now_ts)
		if type(h.health) == "table" and h.health.dead == true then
			return "dead"
		end

		local has_live_target, target = false, nil
		if type(h.soldier) == "table" and h.soldier.target_id ~= nil then
			if type(store) == "table" and type(store.entities) == "table" then
				target = store.entities[h.soldier.target_id]
				if type(target) == "table" and not (type(target.health) == "table" and target.health.dead == true) then
					has_live_target = true
				end
			else
				has_live_target = true
			end
		end

		local anim_name = (type(h.render) == "table" and type(h.render.sprites) == "table"
			and type(h.render.sprites[1]) == "table" and type(h.render.sprites[1].name) == "string")
			and h.render.sprites[1].name or nil
		local anim_lc = anim_name and string.lower(anim_name) or ""
		local is_walk_anim = (string.sub(anim_lc, 1, 4) == "walk"
			or string.sub(anim_lc, 1, 8) == "teleport"
			or string.sub(anim_lc, 1, 3) == "run")

		local rally_new = (type(h.nav_rally) == "table" and h.nav_rally.new == true)
		local has_wps = (type(h.nav_grid) == "table" and type(h.nav_grid.waypoints) == "table" and #h.nav_grid.waypoints > 0)
		local moving_vel = (type(h.motion) == "table" and type(h.motion.speed) == "table"
			and ((finite_num(h.motion.speed.x) or 0) ~= 0 or (finite_num(h.motion.speed.y) or 0) ~= 0))

		local hit = h.regen and finite_num(h.regen.last_hit_ts)
		local contact = (has_live_target and target and target.enemy and "target")
			or (hit and hit > 0 and now_ts >= hit and now_ts - hit <= 2 and "hit") or nil
		-- Native ranged attacks also clear motion.arrived while standing still.
		if rally_new or has_wps or moving_vel or is_walk_anim then
			return "moving", contact
		end

		if has_live_target then
			return "engaged", contact
		end

		if #anim_lc > 0 then
			local idle_anim = (type(h.idle_flip) == "table" and type(h.idle_flip.last_animation) == "string")
				and string.lower(h.idle_flip.last_animation) or "idle"
			local is_non_combat_anim = (anim_lc == idle_anim
				or string.sub(anim_lc, 1, 4) == "idle"
				or string.sub(anim_lc, 1, 4) == "walk"
				or string.sub(anim_lc, 1, 5) == "death"
				or string.sub(anim_lc, 1, 4) == "dead"
				or string.sub(anim_lc, 1, 7) == "respawn"
				or string.sub(anim_lc, 1, 7) == "levelup"
				or string.sub(anim_lc, 1, 5) == "raise"
				or anim_lc == "fly")
			if not is_non_combat_anim then
				return "engaged", contact or cast_evidence(h, anim_lc)
			end
		end

		local function attack_recently_fired(list, is_timed_list)
			if type(list) ~= "table" then
				return false
			end
			for _, a in ipairs(list) do
				if type(a) == "table" and not a.disabled then
					local ats = finite_num(a.ts)
					if ats ~= nil and ats > 0 and now_ts >= ats then
						local cd = finite_num(a.cooldown) or 1.5
						local is_basic = ((not is_timed_list) and a.xp_from_skill == nil and cd <= 3.5)
							or (is_timed_list and (a.animation == "shoot" or cd <= 3.0))
						local win = is_basic and math.min(cd + 0.35, 2.5) or math.min(cd, 1.2)
						if (now_ts - ats) <= win then
							return true
						end
					end
				end
			end
			return false
		end

		if (type(h.melee) == "table" and attack_recently_fired(h.melee.attacks, false))
			or (type(h.ranged) == "table" and attack_recently_fired(h.ranged.attacks, false)) then
			return "engaged", "attack"
		end
		-- Timed skills can set ts even on a failed target search.
		if contact or (type(h.timed_attacks) == "table" and attack_recently_fired(h.timed_attacks.list, true)) then
			return "engaged", contact
		end

		local hp = type(h.health) == "table" and finite_num(h.health.hp) or nil
		local hp_max = type(h.health) == "table" and finite_num(h.health.hp_max) or nil
		if hp ~= nil and hp_max ~= nil and hp_max > 0 and hp < (hp_max - 0.5) then
			if type(h.regen) == "table" and (finite_num(h.regen.health) or 0) > 0 then
				local standoff = finite_num(h.regen.last_hit_standoff_time) or 0
				local lht = finite_num(h.regen.last_hit_ts)
				if lht == nil or lht <= 0 or (now_ts - lht) >= standoff then
					return "healing"
				end
			end
		end

		return "idle"
	end

	-- Shared by the simulation tick and get_state. Duplicate reads of a frozen
	-- tick add no time. Never bridge a gap in observations or an empty battlefield.
	local function track_hero_activity(g, h, active, now, state, evidence)
		local id = h.id
		if active and state == "idle" then
			M.tracker.hero_idle_since[id] = M.tracker.hero_idle_since[id] or now
		else
			M.tracker.hero_idle_since[id] = nil
		end
		if not active or state == "dead" or is_gui_hidden(g) or not is_in_active_battle(g) then
			M.tracker.hero_contact[id] = nil
			return
		end
		local rec = M.tracker.hero_contact[id]
		if not rec or now < rec.last or now - rec.last > 1 then
			rec = { since = now }
			M.tracker.hero_contact[id] = rec
		end
		rec.last = now
		if evidence == "support" then
			rec.support = now
		elseif evidence then
			rec.since = now
		end
		local gap = now - rec.since
		return gap >= 8 and math.floor(gap) or nil, rec.support and now - rec.support < 8 or nil
	end

	local function snapshot_hero_skill_levels(h)
		local out = {}
		if type(h) == "table" and type(h.hero) == "table" and type(h.hero.skills) == "table" then
			for sname, sdata in pairs(h.hero.skills) do
				if type(sdata) == "table" then
					out[tostring(sname)] = finite_num(sdata.level) or 0
				end
			end
		end
		return out
	end

	local function record_hero_level_up(h, g, from_signal)
		if type(h) ~= "table" or h.id == nil or type(h.hero) ~= "table" or is_hero_clone(h) then
			return nil
		end
		local hid = h.id
		local cur_lv = finite_num(h.hero.level) or 1
		local cur_skills = snapshot_hero_skill_levels(h)
		local prev = M.tracker.hero_last_level[hid]
		if prev == nil then
			M.tracker.hero_last_level[hid] = { level = cur_lv, skills = cur_skills }
			if not from_signal then
				return nil
			end
			prev = { level = math.max(1, cur_lv - 1), skills = {} }
		end
		if cur_lv <= prev.level then
			prev.skills = cur_skills
			return nil
		end

		local skill_changes = {}
		for sk_name, new_lv in pairs(cur_skills) do
			local old_lv = (type(prev.skills) == "table" and prev.skills[sk_name]) or 0
			if new_lv > old_lv then
				table.insert(skill_changes, {
					id = sk_name,
					old_lv = old_lv,
					new_lv = new_lv,
					unlocked = (old_lv == 0 and new_lv > 0),
				})
			end
		end
		table.sort(skill_changes, function(a, b)
			return a.id < b.id
		end)

		M.tracker.hero_last_level[hid] = { level = cur_lv, skills = cur_skills }
		local payload = {
			hero_id = hid,
			template_name = h.template_name,
			old_lv = prev.level,
			lv = cur_lv,
			skill_changes = skill_changes,
		}
		push_event("hero_level_up", payload, g)
		M.tracker.hero_level_up_pending = payload
		return payload
	end

	local function extract_skill_effective_params(sdata, matched_atk, ctrl, eff_lv, entity_db)
		local f_friend = finite_num(rawget(_G, "F_FRIEND")) or 1024
		local mod_tpl = (matched_atk ~= nil and type(matched_atk.mod) == "string")
			and get_entity_template_safe(entity_db, matched_atk.mod) or nil
		local bullet_tpl = (matched_atk ~= nil and type(matched_atk.bullet) == "string")
			and get_entity_template_safe(entity_db, matched_atk.bullet) or nil
		local entity_tpl = (matched_atk ~= nil and type(matched_atk.entity) == "string")
			and get_entity_template_safe(entity_db, matched_atk.entity) or nil
		local ult_tpl = (ctrl ~= nil) and get_entity_template_safe(entity_db, ctrl) or nil

		local params = {}
		local radius = pick_level_val(sdata.radius or sdata.damage_radius, eff_lv)
			or (matched_atk and (finite_num(matched_atk.damage_radius) or finite_num(matched_atk.radius)))
			or (bullet_tpl and type(bullet_tpl.bullet) == "table" and finite_num(bullet_tpl.bullet.damage_radius))
			or (entity_tpl and type(entity_tpl.aura) == "table" and finite_num(entity_tpl.aura.radius))
			or (ult_tpl and finite_num(ult_tpl.radius))
		if radius ~= nil and radius > 2 then
			params.radius = round2(radius)
		end

		local rng = pick_level_val(sdata.max_range or sdata.range, eff_lv)
			or (matched_atk and finite_num(matched_atk.max_range))
		if rng ~= nil and rng > 0 and rng < 9000 then
			params.range = round2(rng)
		end

		local dur = pick_level_val(sdata.duration or sdata.stun_duration, eff_lv)
			or (matched_atk and finite_num(matched_atk.duration))
			or (mod_tpl and type(mod_tpl.modifier) == "table" and finite_num(mod_tpl.modifier.duration))
			or (entity_tpl and type(entity_tpl.aura) == "table" and finite_num(entity_tpl.aura.duration))
			or (ult_tpl and finite_num(ult_tpl.duration))
		if dur ~= nil and dur > 0 then
			params.duration = round2(dur)
		end

		local targets_allies = false
		if matched_atk ~= nil and type(matched_atk.vis_flags) == "number" and bit.band(matched_atk.vis_flags, f_friend) ~= 0 then
			targets_allies = true
		elseif entity_tpl ~= nil and type(entity_tpl.aura) == "table" and type(entity_tpl.aura.vis_flags) == "number"
			and bit.band(entity_tpl.aura.vis_flags, f_friend) ~= 0 then
			targets_allies = true
		elseif mod_tpl ~= nil then
			if type(mod_tpl.courage) == "table" or finite_num(mod_tpl.range_factor) ~= nil
				or finite_num(mod_tpl.cooldown_factor) ~= nil or finite_num(mod_tpl.inflicted_damage_factor) ~= nil
				or finite_num(mod_tpl.extra_armor) ~= nil then
				targets_allies = true
			elseif type(mod_tpl.hps) == "table" and matched_atk ~= nil then
				local anim_lc = string.lower(tostring(matched_atk.animation or ""))
				if anim_lc ~= "drink" and (finite_num(matched_atk.max_range) or 0) >= 0 then
					local mod_lc = string.lower(tostring(matched_atk.mod or ""))
					if string.find(mod_lc, "heal", 1, true) ~= nil or string.find(mod_lc, "soul", 1, true) ~= nil then
						targets_allies = true
					end
				end
			end
		end
		if targets_allies then
			params.targets_allies = true
		end

		if mod_tpl ~= nil and (finite_num(mod_tpl.range_factor) ~= nil or finite_num(mod_tpl.cooldown_factor) ~= nil) then
			params.tower_buff = true
		end

		if entity_tpl ~= nil and (entity_tpl.soldier ~= nil or entity_tpl.hero ~= nil) then
			params.summons = true
		end

		local dmin = pick_level_val(sdata.damage_min or sdata.min_damage or sdata.bomb_damage_min, eff_lv)
		local dmax = pick_level_val(sdata.damage_max or sdata.max_damage or sdata.bomb_damage_max, eff_lv)
		if dmax ~= nil and dmax > 0 then
			params.damage_avg = round2(((dmin or dmax) + dmax) / 2)
		else
			local dmg_flat = pick_level_val(sdata.damage or sdata.extra_damage, eff_lv)
			if dmg_flat ~= nil and dmg_flat > 0 then
				params.damage_avg = round2(dmg_flat)
			end
		end

		local cnt = pick_level_val(sdata.count or sdata.loops or sdata.total_targets, eff_lv)
		if cnt == nil and finite_num(sdata.count_base) ~= nil and finite_num(sdata.count_inc) ~= nil then
			cnt = sdata.count_base + eff_lv * sdata.count_inc
		end
		if cnt ~= nil and cnt > 0 then
			params.count = round2(cnt)
		end

		if mod_tpl ~= nil and type(mod_tpl.courage) == "table" then
			local ainc = finite_num(mod_tpl.courage.armor_inc)
			if ainc ~= nil and ainc > 0 then
				params.armor_inc = round2(ainc)
			end
		end

		for _, _ in pairs(params) do
			return params
		end
		return nil
	end

	local function collect_hero_active_attacks(h)
		local out = {}
		local function add_list(list, require_special, skip_basic_timed)
			if type(list) ~= "table" then
				return
			end
			for idx, atk in ipairs(list) do
				if type(atk) == "table" then
					local anim = type(atk.animation) == "string" and atk.animation or nil
					local xp_skill = type(atk.xp_from_skill) == "string" and atk.xp_from_skill or nil
					local cd = finite_num(atk.cooldown)
					local is_basic = (anim == "attack" or anim == "attack1" or anim == "attack2" or (anim == "shoot" and (cd == nil or cd <= 3.5)))
					local is_basic_timed = skip_basic_timed and (idx == 1 and anim == "shoot" and cd ~= nil and cd <= 3.0)
					if (not is_basic_timed) and ((not require_special) or (xp_skill ~= nil) or (cd ~= nil and cd >= 2 and not is_basic)) then
						local tokens = {}
						if xp_skill ~= nil then
							table.insert(tokens, xp_skill)
						end
						if anim ~= nil then
							table.insert(tokens, anim)
						end
						if type(atk.name) == "string" then
							table.insert(tokens, atk.name)
						end
						if type(atk.id) == "string" then
							table.insert(tokens, atk.id)
						end
						if type(atk.mod) == "string" then
							table.insert(tokens, atk.mod)
						end
						if type(atk.entity) == "string" then
							table.insert(tokens, atk.entity)
						end
						if type(atk.bullet) == "string" then
							table.insert(tokens, atk.bullet)
						end
						table.insert(out, {
							idx = idx,
							atk = atk,
							tokens = tokens,
						})
					end
				end
			end
		end
		if type(h.timed_attacks) == "table" then
			add_list(h.timed_attacks.list, false, true)
		end
		if type(h.melee) == "table" then
			add_list(h.melee.attacks, true, false)
		end
		if type(h.ranged) == "table" then
			add_list(h.ranged.attacks, true, false)
		end
		if type(h.custom_attack) == "table" then
			add_list({ h.custom_attack }, false, false)
		end
		return out
	end

	local function compute_hero_revive_sec(g, h)
		if type(h.health) ~= "table" or h.health.dead ~= true or is_hero_clone(h) then
			return nil
		end
		local store = g.store
		local now_tick_ts = finite_num(store.tick_ts) or 0
		local del_after = finite_num(h.health.delete_after)
		if del_after == nil then
			local dts = finite_num(h.health.death_ts)
			local dlife = finite_num(h.health.dead_lifetime)
			if dts ~= nil and dlife ~= nil then
				del_after = dts + dlife
			end
		end
		if del_after ~= nil then
			return round2(math.max(0, del_after - now_tick_ts))
		end
		-- Fallback: game_gui.heroes[i].death_start_ts (verified game_gui.lua P#110 L1828)
		local dlife = finite_num(h.health.dead_lifetime)
		if dlife ~= nil and type(g.game_gui) == "table" and type(g.game_gui.heroes) == "table" then
			local now_ts = finite_num(store.ts) or now_tick_ts
			for _, gh in ipairs(g.game_gui.heroes) do
				if type(gh) == "table" and gh.hero_id == h.id then
					local dsts = finite_num(gh.death_start_ts)
					if dsts ~= nil then
						return round2(math.max(0, (dsts + dlife) - now_ts))
					end
				end
			end
		end
		return nil
	end

	-- Desktop PowerButton.initialize sets a 2s placeholder (game_gui.lua:1859).
	-- Power3Button.fire copies the actual controller cooldown at L2101.
	local function ultimate_cooldown(btn, start_ts, controller)
		local total = finite_num(btn.cooldown_time)
		if btn.mode ~= "cooldown" and start_ts == nil and total == 2 then
			local initialized = controller and finite_num(controller.cooldown)
			if initialized and initialized > 0 then return initialized end
		end
		return total or 0
	end

	local function collect_heroes(g)
		local store = g.store
		local now_ts = finite_num(store.tick_ts) or 0
		local now_ui_ts = finite_num(store.ts) or now_ts
		local entity_db = safe_require("entity_db")
		local enemies_alive = has_alive_enemies(store)
		local hero_entities = collect_hero_entities(g)
		local heroes = {}
		for _, h in ipairs(hero_entities) do
			local clone_flag = is_hero_clone(h)
			local dead = (type(h.health) == "table" and h.health.dead == true) or false
			local prog = resolve_hero_progression(h, clone_flag)
			local combat_profile = build_hero_combat_profile(h, prog.lv, clone_flag)
			local hero_state, evidence = classify_hero_state(h, store, now_ts)

			-- Seed hero_last_level on first observation so subsequent hero-level-increased diffs skill changes
			if h.id ~= nil and not clone_flag and M.tracker.hero_last_level[h.id] == nil then
				M.tracker.hero_last_level[h.id] = {
					level = prog.lv,
					skills = snapshot_hero_skill_levels(h),
				}
			end

			local idle_sec, no_contact, supporting = 0
			if h.id ~= nil and not clone_flag then
				no_contact, supporting = track_hero_activity(g, h, enemies_alive, now_ts, hero_state, evidence)
				if M.tracker.hero_idle_since[h.id] then
					idle_sec = math.max(0, now_ts - M.tracker.hero_idle_since[h.id])
				end
			end

			local hero_pfx = (type(h.info) == "table" and type(h.info.i18n_key) == "string" and #h.info.i18n_key > 0)
				and h.info.i18n_key or string.upper(tostring(h.template_name or ""))
			local hero_name_loc = clean_desc_text(lookup_i18n_msg(hero_pfx .. "_NAME"), 48)
			local special_summary = clean_desc_text(lookup_i18n_msg(hero_pfx .. "_SPECIAL"), 80)

			local active_attacks = collect_hero_active_attacks(h)
			local used_attacks = {}
			local skills = {}
			local any_skill_desc = false

			if type(h.hero) == "table" and type(h.hero.skills) == "table" then
				for sname, sdata in pairs(h.hero.skills) do
					if type(sdata) == "table" then
						local sk_name = tostring(sname)
						local lvl = finite_num(sdata.level) or 0
						local ctrl = type(sdata.controller_name) == "string" and sdata.controller_name or nil
						local max_lvl = 3
						local unlock_lv = nil
						if type(sdata.hr_cost) == "table" and #sdata.hr_cost > 0 then
							max_lvl = #sdata.hr_cost
						elseif type(sdata.xp_level_steps) == "table" then
							local best_max = 0
							for k_lv, sk_lv in pairs(sdata.xp_level_steps) do
								local kn = tonumber(k_lv)
								local sn = finite_num(sk_lv)
								if sn ~= nil and sn > best_max then
									best_max = sn
								end
								if kn ~= nil and sn == 1 and (unlock_lv == nil or kn < unlock_lv) then
									unlock_lv = kn
								end
							end
							if best_max > 0 then
								max_lvl = best_max
							end
						elseif lvl > max_lvl then
							max_lvl = lvl
						end

						local entry = {
							name = sk_name,
							level = lvl,
							max_level = max_lvl,
						}
						if unlock_lv ~= nil then
							entry.unlock_lv = unlock_lv
						end
						if ctrl ~= nil then
							entry.controller_name = ctrl
						end

						local matched_atk = nil
						if sk_name == "ultimate" or ctrl ~= nil then
							if clone_flag then
								entry = nil
							else
								entry.kind = "ultimate"
								local p3 = (type(g.game_gui) == "table") and g.game_gui.power_3 or nil
								local ult_tpl = ctrl and get_entity_template_safe(entity_db, ctrl) or nil
								if type(p3) == "table" then
									local mode = tostring(p3.mode or "unknown")
									local cd_start = (type(p3.cooldown_view) == "table" and finite_num(p3.cooldown_view.start_ts))
										or finite_num(p3.start_ts)
									local cd_total = ultimate_cooldown(p3, cd_start, ult_tpl)
									local cd_rem = 0
									if mode == "cooldown" and cd_start ~= nil then
										cd_rem = math.max(0, cd_total - (now_ui_ts - cd_start))
									elseif mode == "locked" then
										cd_rem = nil
									end
									local ready = (not dead) and (mode == "default" or mode == "unlocked" or mode == "ready" or mode == "selected" or mode == "highlighted")
									entry.ready = ready
									if cd_rem ~= nil then
										entry.cooldown_remaining = round2(cd_rem)
									end
									if cd_total > 0 then
										entry.cooldown_total = round2(cd_total)
									end
								else
									entry.ready = (not dead) and (lvl > 0)
									local cd_total = ult_tpl and finite_num(ult_tpl.cooldown) or nil
									if cd_total ~= nil and cd_total > 0 then
										entry.cooldown_total = round2(cd_total)
									end
								end
							end
						else
							-- Match against hero timed/special attacks to classify active vs passive
							local matched_i = nil
							for ai, ainfo in ipairs(active_attacks) do
								if not used_attacks[ai] then
									for _, tok in ipairs(ainfo.tokens) do
										if tok ~= nil and skill_key_matches(sk_name, tok) then
											matched_i = ai
											matched_atk = ainfo.atk
											break
										end
									end
									if matched_atk ~= nil then
										break
									end
								end
							end

							local eff_cd_lv = (lvl > 0) and lvl or 1
							local sk_cd = pick_level_val(sdata.cooldown, eff_cd_lv)
							if matched_atk ~= nil then
								used_attacks[matched_i] = true
								entry.kind = "active"
								local cd_total = finite_num(matched_atk.cooldown) or sk_cd
								if cd_total ~= nil and cd_total > 0 then
									entry.cooldown_total = round2(cd_total)
								end
								local disabled = (matched_atk.disabled == true) or (lvl <= 0)
								if disabled then
									entry.ready = false
								elseif cd_total ~= nil and cd_total > 0 then
									local ts = finite_num(matched_atk.ts)
									local cd_rem = (ts ~= nil) and math.max(0, cd_total - (now_ts - ts)) or 0
									entry.ready = (not dead) and (cd_rem <= 0.05)
									entry.cooldown_remaining = round2(cd_rem)
								else
									entry.ready = (not dead)
								end
							elseif sk_cd ~= nil then
								entry.kind = "active"
								if sk_cd > 0 then
									entry.cooldown_total = round2(sk_cd)
								end
								if lvl <= 0 then
									entry.ready = false
								else
									local ts = finite_num(sdata.ts)
									local cd_rem = (ts ~= nil) and math.max(0, sk_cd - (now_ts - ts)) or 0
									entry.ready = (not dead) and (cd_rem <= 0.05)
									entry.cooldown_remaining = round2(cd_rem)
								end
							else
								entry.kind = "passive"
							end
						end

						if entry ~= nil then
							-- Populate effective params & localized desc:
							-- KR2/3 persistent regular lv==0 skills omit desc & params (prevents hallucination & saves tokens).
							-- KR3 ultimate (power_3) is castable at base rank 0; KR1 stage_reset lv==0 previews Lv1 unlock mechanics.
							local include_details = (lvl > 0) or (prog.mode == "stage_reset") or (entry.kind == "ultimate" and ctrl ~= nil)
							if include_details then
								local eff_lv = (lvl > 0) and lvl or ((entry.kind == "ultimate") and 0 or 1)
								local sk_params = extract_skill_effective_params(sdata, matched_atk, ctrl, eff_lv, entity_db)
								if sk_params ~= nil then
									entry.params = sk_params
								end
								local sk_key = string.upper(tostring((type(sdata.key) == "string" and #sdata.key > 0) and sdata.key or sk_name))
								local desc_lv = math.max(1, math.min(max_lvl, lvl > 0 and lvl or 1))
								local raw_desc = lookup_i18n_msg(hero_pfx .. "_" .. sk_key .. "_DESCRIPTION_" .. tostring(desc_lv))
									or lookup_i18n_msg(hero_pfx .. "_" .. sk_key .. "_DESCRIPTION_1")
									or lookup_i18n_msg(hero_pfx .. "_" .. sk_key .. "_DESCRIPTION")
									or lookup_i18n_msg(hero_pfx .. "_" .. sk_key .. "_MENUBOTTOM_DESCRIPTION")
								local clean_desc = clean_desc_text(raw_desc, 110)
								if clean_desc ~= nil then
									entry.desc = clean_desc
									any_skill_desc = true
								end
							end
							table.insert(skills, entry)
						end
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

			local hero_entry = {
				id = h.id,
				template_name = h.template_name,
				pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
				hp = type(h.health) == "table" and finite_num(h.health.hp) or nil,
				hp_max = type(h.health) == "table" and finite_num(h.health.hp_max) or nil,
				dead = dead,
				level = prog.lv,
				lv = prog.lv,
				xp = type(h.hero) == "table" and finite_num(h.hero.xp) or nil,
				state = hero_state,
				no_contact_sec = no_contact,
				recent_support = supporting,
				rally_pos = rally_pos,
				combat_profile = combat_profile,
				progression = prog,
				skills = skills,
			}
			if prog.xp_pct ~= nil then
				hero_entry.xp_pct = prog.xp_pct
			end
			if not clone_flag and h.id then
				hero_entry.xp_stalled_sec = xp_gap(g, h, enemies_alive, now_ts)
			end
			if idle_sec > 0 then
				hero_entry.idle_sec = round2(idle_sec)
			end
			if hero_name_loc ~= nil then
				hero_entry.name = hero_name_loc
			end
			if (not any_skill_desc) and special_summary ~= nil then
				hero_entry.special_summary = special_summary
			end
			if dead and not clone_flag then
				local rev_sec = compute_hero_revive_sec(g, h)
				if rev_sec ~= nil then
					hero_entry.revive_remaining_sec = rev_sec
				end
			end
			if clone_flag then
				hero_entry.is_clone = true
				if type(h.clone) == "table" then
					local c_ts = finite_num(h.clone.ts)
					local c_dur = finite_num(h.clone.duration)
					if c_ts ~= nil and c_dur ~= nil then
						hero_entry.remaining_sec = round2(math.max(0, (c_ts + c_dur) - now_ts))
					end
				end
			end
			table.insert(heroes, hero_entry)
		end
		return heroes
	end

	local function inspect_ability(g, spec, upgrades_info)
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

		local controller_name, controller, lookup_error
		local entity_db = safe_require("entity_db")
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
					if entity_db and type(entity_db.get_template) == "function" then
						local ok_t, ut = pcall(entity_db.get_template, entity_db, controller_name)
						if not ok_t then
							lookup_error = tostring(ut)
						elseif type(ut) == "table" then
							controller = ut
							cd_total = ultimate_cooldown(btn, cd_start_ts, controller)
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
				elseif not controller or type(controller.can_fire_fn) ~= "function" then
					-- All 16 KR3 spells have a point predicate, including Wilbur.
					unusable_reason = unusable_reason or (lookup_error and "INTERNAL_ERROR" or "ABILITY_UNAVAILABLE")
				end
			end
		end

		local usable = (unusable_reason == nil)
		local out = {
			slot = spec.slot,
			id = spec.id,
			kind = spec.kind,
			target_mode = "point",
			controller_name = controller_name,
			mode = mode,
			ready = usable,
			usable = usable,
			unusable_reason = unusable_reason,
			disabled = disabled,
			cooldown_remaining = cd_rem ~= nil and round2(cd_rem) or nil,
			cooldown_total = round2(cd_total),
		}
		if type(spec.upgrade_class) == "string" and #spec.upgrade_class > 0 then
			out.upgrade_class = spec.upgrade_class
			if type(upgrades_info) == "table" then
				if type(upgrades_info.effective) == "table" and upgrades_info.effective[spec.upgrade_class] ~= nil then
					out.upgrade_level = upgrades_info.effective[spec.upgrade_class]
				end
				if type(upgrades_info.raw) == "table" and upgrades_info.raw[spec.upgrade_class] ~= nil then
					out.upgrade_raw_level = upgrades_info.raw[spec.upgrade_class]
				end
			end
		end
		Air.ability(out, store, entity_db and entity_db.entities)
		return out, btn, controller, lookup_error
	end

	local function collect_abilities(g, upgrades_info)
		local abilities = {}
		for _, spec in ipairs(ABILITY_SPECS) do
			local info = inspect_ability(g, spec, upgrades_info)
			if info then
				table.insert(abilities, info)
			end
		end
		return abilities
	end

	local function list_usable_ability_ids(g)
		local ready_ids, air_ids = {}, {}
		for _, ab in ipairs(collect_abilities(g)) do
			if ab.usable then
				table.insert(ready_ids, ab.id)
				if ab.can_hit_air then table.insert(air_ids, ab.id) end
			end
		end
		return ready_ids, air_ids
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

	local function collect_tunnels(store)
		local tunnels = {}
		for _, e in pairs(store.entities) do
			if e.tunnel and e.tunnel.pick_pi then tunnels[e.tunnel.pick_pi] = e.tunnel end
		end
		return tunnels
	end

	-- ETA is evaluated every frame. Cache arc lengths by the actual node
	-- array, not the path number (the same number recurs in other levels).
	local path_lengths = setmetatable({}, { __mode = "k" })
	local function path_distance(nodes, first, last)
		last = math.min(last, #nodes)
		if first >= last then return 0 end
		local lengths = path_lengths[nodes]
		if not lengths or #lengths ~= #nodes then
			lengths = { 0 }
			for i=2,#nodes do
				local a, b = nodes[i-1], nodes[i]
				lengths[i] = lengths[i-1] + vec_dist(a.x, a.y, b.x, b.y)
			end
			path_lengths[nodes] = lengths
		end
		return lengths[last] - lengths[first]
	end

	-- path_db.nodes_to_goal sums path_end_node along path_connections. Portals
	-- restart at node 1, whereas tunnels have their own pick/place and travel time.
	local function compute_enemy_eta_sec(P, nav, speed, tunnels, last_air_node)
		if not speed or speed <= 0 or not (P and P.paths and nav and nav.pi and nav.ni) then return nil end
		local pi, spi, ni = nav.pi, nav.spi or 1, math.max(1, math.floor(nav.ni))
		local dist, visited, covered = 0, {}, nil
		while pi do
			if visited[pi] then return nil end
			visited[pi] = true
			local paths = P.paths[pi]
			local nodes = paths and (paths[spi] or paths[1])
			if not nodes or #nodes < 2 then return nil end
			local last = (P.path_end_node and P.path_end_node[pi]) or #nodes
			local next_pi = P.path_connections and P.path_connections[pi]
			local tunnel = tunnels and tunnels[pi]
			if tunnel and tunnel.place_pi ~= next_pi then tunnel = nil end
			if tunnel then last = tunnel.pick_ni or (last - 1) end
			if last_air_node then
				local at = last_air_node(nodes, math.min(last, #nodes))
				if at and (at >= ni or pi == nav.pi) then
					covered = dist + path_distance(nodes, ni, at)
				end
			end
			dist = dist + path_distance(nodes, ni, last)
			if tunnel and tunnel.length and (tunnel.speed_factor or 0) > 0 then
				dist = dist + tunnel.length / tunnel.speed_factor
			end
			pi, ni = next_pi, (tunnel and tunnel.place_ni) or 1
		end
		return round2(dist / speed), covered and round2(covered / speed)
	end

	local function eta_reader(store, P)
		local tunnels, last_air_node = collect_tunnels(store), nil
		return function(nav, speed, flying)
			if flying and not last_air_node then
				local db = safe_require("entity_db")
				last_air_node = Air.window_reader(store, db and db.entities, safe_require("utils"))
			end
			return compute_enemy_eta_sec(P, nav, speed, tunnels, flying and last_air_node)
		end
	end

	-- KR1/2 rain. Only project a first hit on the current road and check
	-- the exact proposed point. Never call level:fn_can_power while reading:
	-- it can change the level. Random scatter and later hits aren't predicted.
	local function collect_rain_targets(data)
		local fall
		for _, a in ipairs(data.abilities) do
			if a.usable and a.fall then fall = a.fall end
		end
		if not fall then return end
		local P, GR = safe_require("path_db"), safe_require("grid_db")
		if not (P and P.paths and P.valid_node_nearby and GR and GR.cell_is and NF_POWER_1) then return end
		local function legal(x, y)
			if (TERRAIN_CLIFF and GR:cell_is(x, y, TERRAIN_CLIFF))
				or (TERRAIN_FAERIE and GR:cell_is(x, y, TERRAIN_FAERIE)) then return false end
			return P:valid_node_nearby(x, y, 10/7, NF_POWER_1) == true or (TERRAIN_WATER and GR:cell_is(x, y, TERRAIN_WATER))
		end
		for _, e in ipairs(data.enemies) do
			local path = P.paths[e.path_index]
			local nodes = path and (path[e.subpath_index] or path[1])
			local ni, speed = e.node_index, e.effective_speed
			if nodes and ni and nodes[ni] and speed and e.pos then
				local last = math.min(P.path_end_node and P.path_end_node[e.path_index] or #nodes, #nodes)
				local best, error_px, timely = nil, (fall.radius or 0) * 0.5, false
				-- Search around the projected point, allowing a small step back
				-- from an invalid exit tile. Avoid aiming across a portal.
				for i=math.max(1, ni-4),last do
					local x, y = round2(nodes[i].x), round2(nodes[i].y)
					local delay = math.abs(fall.top - y) / fall.speed
					local travel = i < ni and -path_distance(nodes,i,ni) or path_distance(nodes,ni,i)
					local miss = math.abs(travel - speed*delay)
					if travel > speed*delay + error_px then break end
					if not e.eta_sec or e.eta_sec > delay then
						timely = true
						if miss < error_px and legal(x,y) then
							best = { lead_pos={x=x,y=y}, first_impact_sec=round2(delay) }
							error_px = miss
						end
					end
				end
				e.rain_target = best or { reason=timely and "no_verified_point" or "too_late" }
			end
		end
	end

	local function is_enemy_blocked(e, entities)
		if type(e.enemy) ~= "table" or type(e.enemy.blockers) ~= "table" then
			return false
		end
		for _, bid in ipairs(e.enemy.blockers) do
			if bid ~= nil then
				if type(entities) == "table" then
					local b = entities[bid]
					if type(b) == "table" and not (type(b.health) == "table" and b.health.dead == true) then
						return true
					end
				else
					return true
				end
			end
		end
		return false
	end

	-- Store the release boundary when the alert is acknowledged. Editing the
	-- threshold while paused isn't a retreat. A real retreat or control still
	-- rearms the unit, including inside a pack.
	local function acknowledge_leak(row, cfg)
		local n = row.n or 0
		row.warning = row.warning or math.max(n, cfg.leak_danger_nodes) + 5
		if row.tier == 2 then
			row.critical = row.critical or math.max(n, math.min(cfg.leak_critical_nodes, cfg.leak_danger_nodes)) + 5
		end
		row.rearm = nil
	end

	local function more_urgent(a, b)
		if not b then return true end
		if a.tier ~= b.tier then return a.tier > b.tier end
		if a.eta and b.eta and a.eta ~= b.eta then return a.eta < b.eta end
		if a.n ~= b.n then return (a.n or math.huge) < (b.n or math.huge) end
		return a.id < b.id
	end

	local function poll_leaks(store, P, cfg, read_only)
		local warn, crit = cfg.leak_danger_nodes, math.min(cfg.leak_critical_nodes, cfg.leak_danger_nodes)
		local previous = M.tracker.leak_tracks
		local tracks, lanes = {}, {}
		local read_eta = eta_reader(store, P)
		for _, e in pairs(store.entities) do
			local nav = e.nav_path
			if e.enemy and e.id and nav and nav.pi and not (e.health and e.health.dead) then
				local pi, prev = nav.pi, previous[e.id]
				local speed = e.motion and finite_num(e.motion.max_speed)
				if is_enemy_blocked(e, store.entities) or (e.unit and e.unit.is_stunned)
					or (speed and speed <= 0) or (e.count_group and e.count_group.in_limbo) then
					tracks[e.id] = { controlled = true, rearm = prev and (prev.warning ~= nil or prev.rearm) }
				else
					local n = compute_enemy_progress(P, nav)
					local flying = bit.band(e.vis and e.vis.flags or 0, F_FLYING or 128) ~= 0
					local eta, window = read_eta(nav, speed, flying)
					local urgent = (n and n <= crit) or (cfg.leak_critical_eta > 0 and eta and eta <= cfg.leak_critical_eta)
					local deadline = window or eta
					local near = (n and n <= warn) or (cfg.leak_danger_eta > 0 and deadline and deadline <= cfg.leak_danger_eta)
					if near or urgent or (prev and (prev.warning or prev.rearm)) then
						local row = { id=e.id, pi=pi, name=e.template_name, n=n, eta=eta, speed=speed, window=window,
							flying=flying, tier=urgent and 2 or (near and 1 or 0), rearm=prev and (prev.controlled or prev.rearm) }
						if prev and prev.pi == pi and prev.flying == flying then
							if prev.warning and (not n or n <= prev.warning) then
								row.warning = prev.warning
								if prev.critical and (not n or n <= prev.critical) then row.critical = prev.critical end
								if prev.reported then
									row.reported = row.critical and prev.reported or 1
								end
							elseif prev.warning then
								row.rearm = true
							end
						end
						tracks[e.id] = row
						-- Compare against the last reported unit at its CURRENT speed
						-- and location, separately for air and ground on each path.
						if row.warning then
							local lane = lanes[pi] or {}
							lanes[pi] = lane
							local group = lane[flying] or {}
							lane[flying] = group
							local prior = M.tracker.leak_alert_tier[pi]
							prior = prior and prior[flying]
							for tier=1,(row.critical and 2 or 1) do
								local leader = prior and prior[tier] and prior[tier].id
								if not group[tier] or row.id == leader
									or (group[tier].id ~= leader and more_urgent(row, group[tier])) then
									group[tier] = row
								end
							end
						end
					end
				end
			end
		end
		local best
		for _, row in pairs(tracks) do
			if row.tier and row.tier > 0 then
				local group = lanes[row.pi] and lanes[row.pi][row.flying]
				local leader = group and group[row.tier]
				-- Half a second separates an overtake from adjacent pack members.
				local overtaking = (row.reported or 0) < row.tier and leader and row.eta and leader.eta
					and row.eta + 0.5 <= leader.eta
				if not leader or row.rearm or overtaking then
					if more_urgent(row, best) then best = row end
				else
					acknowledge_leak(row, cfg)
				end
			end
		end
		if not read_only then
			M.tracker.leak_tracks = tracks
			M.tracker.leak_alert_tier = lanes
		end
		return best
	end

	-- Only for an enemy already on screen. A modifier can replace either live
	-- mask (even at queue time), or add just one bit such as F_THORN. Project
	-- each mask separately before mapping overlapping names such as poison.
	local function collect_enemy_immunities(e, tpl)
		if not (tpl and tpl.vis and tpl.health and e.vis and e.health) then return nil end
		local base = tpl.vis.bans
		if type(base) ~= "number" or type(tpl.health.immune_to) ~= "number"
			or type(e.vis.bans) ~= "number" or type(e.health.immune_to) ~= "number" then return nil end
		-- Only bans common to all documented phases can be a species fact.
		-- Umbra pieces start at F_ALL and switch to bans_walking (KR2:9123).
		-- Tremors start underground, bandersnatches switch rolling/standing.
		for key, mask in pairs(tpl.vis) do
			if type(key) == "string" and key:match("^bans_") and type(mask) == "number" then
				base = bit.band(base, mask)
			end
		end
		if bit.tobit(tpl.vis.bans) == -1 then
			if bit.tobit(e.vis.bans) == -1 then return nil end
			if tpl.active_vis_bans then base = bit.band(base, tpl.active_vis_bans) end
			if bit.tobit(base) == -1 then return nil end
		end
		local bans = bit.band(e.vis.bans, base)
		local imm = bit.band(e.health.immune_to, tpl.health.immune_to)
		-- An overwritten mask can hide native bits too. Don't let an incomplete
		-- sample erase previously verified facts.
		local verified = bans == bit.tobit(base) and imm == bit.tobit(tpl.health.immune_to)
		local tags = {}
		local seen = {}
		local function add_tag(tag)
			if tag and not seen[tag] then
				seen[tag] = true
				table.insert(tags, tag)
			end
		end

		if imm ~= 0 then
			for _, spec in ipairs(DAMAGE_IMMUNITY_SPECS) do
				local mask = finite_num(rawget(_G, spec.global)) or spec.fallback
				if bit.band(imm, mask) ~= 0 then
					add_tag(spec.tag)
				end
			end
		end

		if bans ~= 0 then
			for _, spec in ipairs(VIS_BAN_IMMUNITY_SPECS) do
				local mask = finite_num(rawget(_G, spec.global)) or spec.fallback
				if bit.band(bans, mask) ~= 0 then
					add_tag(spec.tag)
				end
			end
			-- Same bit, different game_templates.lua consumers in each title.
			local gid = get_game_id()
			if bit.band(bans, 16777216) ~= 0 then
				add_tag(({ kr1="thorn", kr2="twister", kr3="raggify" })[gid])
			end
			if gid == "kr2" and bit.band(bans, 131072) ~= 0 then add_tag("drill") end
			if bit.band(bans, 65536) ~= 0 then add_tag("bleed") end
			if bit.band(bans, 134217728) ~= 0 then add_tag("disintegrate") end
		end

		return #tags > 0 and tags or nil, verified or nil
	end

	local function enemy_passives(e, entry, difficulty)
		-- SU.unit_dodges rejects projectiles unless dodge.ranged is set.
		local d = e.dodge
		if d and finite_num(d.chance) and d.chance > 0 then
			entry.dodge = {
				chance = d.chance, scope = d.ranged and "melee_and_ranged" or "melee_only",
				cooldown_sec = d.cooldown, requires_magic = d.requires_magic,
			}
		end
		local spawn = e.death_spawns
		if not spawn or not spawn.name then return end
		local child = get_entity_template_safe(safe_require("entity_db"), spawn.name)
		if not child then return end
		-- Never reveal the name or stats of a future spawn. A cosmetic FX is
		-- neither a split nor an explosion.
		if child.enemy then
			entry.death_spawn_count = pick_level_val(spawn.quantity, difficulty)
		else
			local hit = child.aura or child.bullet
			-- A spawn-only projectile can inherit damage fields but use DAMAGE_NONE.
			if hit and hit.damage_type ~= (rawget(_G, "DAMAGE_NONE") or 0)
				and hit.damage_max and (hit.radius or hit.damage_radius) then
				entry.death_explosion = { radius = hit.radius or hit.damage_radius,
					damage_min = pick_level_val(hit.damage_min, difficulty),
					damage_max = pick_level_val(hit.damage_max, difficulty) }
			end
		end
	end

	local function collect_enemy_modifiers(store)
		local by_target, invisible = {}, {}
		for _, m in pairs(store.entities) do
			if type(m) == "table" and type(m.modifier) == "table" and m.modifier.target_id ~= nil then
				local tid = m.modifier.target_id
				if m.template_name == "mod_xerxes_invisibility" then invisible[tid] = true end
				local f = type(m.slow) == "table" and finite_num(m.slow.factor) or nil
				if f ~= nil and f > 0 then
					by_target[tid] = (by_target[tid] or 1.0) * f
				end
			end
		end
		return by_target, invisible
	end

	local function collect_enemies(store)
		local path_db = safe_require("path_db")
		local f_flying = finite_num(rawget(_G, "F_FLYING")) or 128
		local f_boss = finite_num(rawget(_G, "F_BOSS")) or 32
		local f_miniboss = finite_num(rawget(_G, "F_MINIBOSS")) or 64
		local f_ranged = finite_num(rawget(_G, "F_RANGED")) or 2
		local enemies = {}

		if type(store.entities) ~= "table" then
			return enemies
		end
		local slow_by_target, invisible = collect_enemy_modifiers(store)
		local read_eta = eta_reader(store, path_db)
		local db = safe_require("entity_db")

		for _, e in pairs(store.entities) do
			if type(e) == "table" and e.enemy ~= nil then
				local dead = (type(e.health) == "table" and e.health.dead == true)
				if not dead then
					local to_goal, progress = compute_enemy_progress(path_db, e.nav_path)
					local vis_flags = (type(e.vis) == "table" and type(e.vis.flags) == "number") and e.vis.flags or 0
					local vis_bans = (type(e.vis) == "table" and type(e.vis.bans) == "number") and e.vis.bans or 0
					local flying = (bit.band(vis_flags, f_flying) ~= 0)
					local is_boss = (bit.band(vis_flags, f_boss) ~= 0)
					local is_miniboss = (bit.band(vis_flags, f_miniboss) ~= 0)
					local ranged = (type(e.ranged) == "table" and type(e.ranged.attacks) == "table" and #e.ranged.attacks > 0)
					local ranged_banned = bit.band(vis_bans, f_ranged) ~= 0

					local blocked = is_enemy_blocked(e, store.entities)
					local stunned = (type(e.unit) == "table" and e.unit.is_stunned == true) or false
					-- Verified in all/scripts.lua P#122: mod_slow already multiplies e.motion.max_speed directly.
					-- Never multiply max_speed by slow_factor again (prevents double-slow bug).
					local raw_speed = type(e.motion) == "table" and finite_num(e.motion.max_speed) or nil
					local limbo = e.count_group and e.count_group.in_limbo
					local eff_speed = (blocked or stunned or limbo) and 0 or raw_speed
					local eta, window = read_eta(e.nav_path, eff_speed, flying)
					local slow_f = (e.id ~= nil) and slow_by_target[e.id] or nil
					if slow_f ~= nil and slow_f >= 0.999 then
						slow_f = nil
					end

					local entry = {
						id = e.id,
						template_name = e.template_name,
						pos = type(e.pos) == "table" and { x = round2(e.pos.x), y = round2(e.pos.y) } or nil,
						hp = type(e.health) == "table" and round2(e.health.hp) or nil,
						hp_max = type(e.health) == "table" and round2(e.health.hp_max) or nil,
						armor = type(e.health) == "table" and round2(e.health.armor) or 0,
						magic_armor = type(e.health) == "table" and round2(e.health.magic_armor) or 0,
						lives_cost = (type(e.enemy) == "table" and finite_num(e.enemy.lives_cost)) or 1,
						flying = flying,
						speed = raw_speed ~= nil and round2(raw_speed) or nil,
						effective_speed = eff_speed ~= nil and round2(eff_speed) or nil,
						eta_sec = eta, aa_window_sec = window,
						path_index = type(e.nav_path) == "table" and e.nav_path.pi or nil,
						subpath_index = type(e.nav_path) == "table" and e.nav_path.spi or nil,
						node_index = type(e.nav_path) == "table" and e.nav_path.ni or nil,
						nodes_to_goal = to_goal,
						progress = progress,
					}
					if blocked then
						entry.blocked = true
					end
					if stunned then
						entry.stunned = true
					end
					if slow_f ~= nil then
						entry.slow_factor = round2(slow_f)
					end
					if is_boss then
						entry.is_boss = true
					end
					if is_miniboss then
						entry.is_miniboss = true
					end
					if ranged then
						entry.ranged = true
					end
					if ranged_banned then
						-- KR2 game_scripts:951-972,7569-7580. F_RANGED alone
						-- also occurs during teleport, burrowing and boss phases.
						local hiding = e.hidden and F_TWISTER
							and vis_bans == bit.bor(F_BLOCK, f_ranged, F_BLOOD, F_TWISTER)
						if bit.tobit(vis_bans) ~= -1 and (hiding or invisible[e.id]) then
							entry.stealth = true
						else
							entry.ranged_untargetable = true
						end
					end
					local tpl = get_entity_template_safe(db, e.template_name)
					entry.immune_to, entry.immunity_verified = collect_enemy_immunities(e, tpl)
					enemy_passives(e, entry, store.level_difficulty)
					table.insert(enemies, entry)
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

	-- Only at a stop. Recent damage plus a shooter that can still target this
	-- particular unit indicates exposure. Enemy arrows can lack a source_id.
	local function collect_ranged_pressure(store, data)
		local now = finite_num(store.tick_ts) or 0
		local shooters, holding = {}, {}
		for _, row in ipairs(data.enemies) do
			local e = store.entities[row.id]
			if e and row.blocked then
				for _, id in ipairs(e.enemy.blockers) do holding[id] = true end
			end
			if e and row.ranged then
				local recent = false
				for _, a in ipairs(e.ranged.attacks) do
					local range = finite_num(a.max_range)
					if not a.disabled and range and range > 0 and type(a.bullet) == "string" and a.bullet ~= "" then
						row.ranged_range = math.max(range, row.ranged_range or 0)
						local ts = finite_num(a.ts)
						if ts and ts > 0 and now >= ts and now - ts <= 3 then recent = true end
					end
				end
				if recent and not row.blocked and not row.stunned then shooters[#shooters + 1] = e end
			end
		end
		if #shooters == 0 then return end

		local SU = require("script_utils")
		local function threat_id(unit)
			local hit = unit.regen and finite_num(unit.regen.last_hit_ts)
			if not hit or hit <= 0 or now < hit or now - hit > 2 or not unit.health or unit.health.dead
				or not unit.pos or not unit.vis or not unit.unit then return nil end
			if unit.health.hp and unit.health.hp == unit.health.hp_max then return nil end
			for _, enemy in ipairs(shooters) do
				if SU.can_range_soldier(store, enemy, unit) then return enemy.id end
			end
		end
		for _, h in ipairs(data.heroes) do
			local hero = store.entities[h.id]
			if hero and not h.is_clone and not holding[h.id] then h.ranged_threat_id = threat_id(hero) end
		end
		for _, t in ipairs(data.towers) do
			if t.can_rally and t.soldiers and t.soldiers.alive > 0 and not t.blocked and not t.constructing then
				local threat
				local tower = store.entities[t.id]
				for _, s in pairs(tower and tower.barrack.soldiers or {}) do
					-- A rally order would move the whole squad, including its blockers.
					local soldier = type(s) == "table" and store.entities[s.id]
					if soldier and holding[s.id] then
						threat = nil
						break
					end
					if soldier then threat = threat or threat_id(soldier) end
				end
				t.ranged_threat_id = threat
			end
		end
	end

	-- Human-fair skull-flag preview for ONLY the immediate ready next wave (never leaks future waves).
	-- Verified against all/systems.lua P#8, all/gui_utils.lua P#8, all/utils.lua P#77, game_settings.lua.
	local function collect_next_wave_preview(store)
		if store.waves_finished == true then
			return nil
		end
		local grp = store.next_wave_group_ready
		if grp == nil or grp == false then
			return nil
		end

		local cur_wave = finite_num(store.wave_group_number) or 0
		if type(grp) ~= "table" then
			return {
				ready = true,
				wave_number = cur_wave + 1,
				paths = {},
				has_flying = false,
				countdown_sec = nil,
				early_call_gold = 0,
				enemies = {},
			}
		end

		local wave_num = finite_num(grp.group_idx) or (cur_wave + 1)
		local path_db = safe_require("path_db")
		local entity_db = safe_require("entity_db")
		local f_flying = finite_num(rawget(_G, "F_FLYING")) or 128

		local path_set = {}
		local paths_list = {}
		local has_flying = false
		local creep_counts = {}

		if type(grp.waves) == "table" then
			for _, w in pairs(grp.waves) do
				if type(w) == "table" then
					local pi = finite_num(w.path_index)
					local path_active = true
					if pi ~= nil and type(path_db) == "table" and type(path_db.is_path_active) == "function" then
						local ok_a, v = pcall(path_db.is_path_active, path_db, pi)
						if ok_a then
							path_active = (v == true)
						end
					end
					if path_active then
						if pi ~= nil and not path_set[pi] then
							path_set[pi] = true
							table.insert(paths_list, pi)
						end
						if w.some_flying == true then
							has_flying = true
						end
						if type(w.spawns) == "table" then
							for _, sp in pairs(w.spawns) do
								if type(sp) == "table" and type(sp.creep) == "string" then
									local max_n = finite_num(sp.max) or 0
									local max_same = finite_num(sp.max_same) or 0
									if type(sp.creep_aux) == "string" and max_same > 0 and max_n > 0 then
										local ce = nil
										local cc = 0
										for _ = 1, max_n do
											if not ce then
												ce = sp.creep
											elseif cc >= max_same then
												creep_counts[ce] = (creep_counts[ce] or 0) + cc
												ce = (ce == sp.creep) and sp.creep_aux or sp.creep
												cc = 0
											end
											cc = cc + 1
										end
										if ce and cc > 0 then
											creep_counts[ce] = (creep_counts[ce] or 0) + cc
										end
									elseif max_n > 0 then
										creep_counts[sp.creep] = (creep_counts[sp.creep] or 0) + max_n
									end
								end
							end
						end
					end
				end
			end
		end

		table.sort(paths_list)

		-- Mask enemy template names unless already seen in the active save's encyclopedia (store.seen).
		local has_save_seen = (type(store.seen) == "table")
		local is_iron = (store.level_mode == (finite_num(rawget(_G, "GAME_MODE_IRON")) or 3))
		local named_enemies = {}
		local unseen_count = 0

		for creep, cnt in pairs(creep_counts) do
			if cnt > 0 then
				if (not has_flying) and entity_db and type(entity_db.get_template) == "function" then
					local ok_t, ct = pcall(entity_db.get_template, entity_db, creep)
					if ok_t and type(ct) == "table" and type(ct.vis) == "table" and type(ct.vis.flags) == "number" then
						if bit.band(ct.vis.flags, f_flying) ~= 0 then
							has_flying = true
						end
					end
				end
				local seen = false
				if has_save_seen then
					seen = (store.seen[creep] == true)
				else
					seen = (M.tracker.seen_enemy_types[creep] == true)
				end
				if seen then
					local item = { template = creep }
					if not is_iron then
						item.count = cnt
					end
					table.insert(named_enemies, item)
				else
					unseen_count = unseen_count + cnt
				end
			end
		end

		table.sort(named_enemies, function(a, b)
			return a.template < b.template
		end)
		if unseen_count > 0 then
			local unk = { template = "?" }
			if not is_iron then
				unk.count = unseen_count
			end
			table.insert(named_enemies, unk)
		end

		-- Exact countdown and early-call gold bounty matching all/systems.lua P#8 L450-496
		local countdown_sec = nil
		local early_call_gold = 0
		if wave_num > 1 and cur_wave > 0 then
			local fps = finite_num(rawget(_G, "FPS")) or 30
			local interval_ticks = finite_num(grp.interval)
			if interval_ticks ~= nil then
				local interval_sec = interval_ticks / fps
				local elapsed = (finite_num(store.tick_ts) or 0) - (finite_num(store.last_wave_ts) or 0)
				local rem = math.max(0, interval_sec - elapsed)
				countdown_sec = round2(rem)
				local rem_round = math.floor(rem + 0.5)
				local gs = safe_require("game_settings")
				local rate = (type(gs) == "table" and finite_num(gs.early_wave_reward_per_second)) or 1
				local factor = 1
				local endless_mode = finite_num(rawget(_G, "GAME_MODE_ENDLESS")) or 4
				if store.level_mode == endless_mode then
					local wave_db = safe_require("wave_db")
					if type(wave_db) == "table" and type(wave_db.get_endless_early_wave_reward_factor) == "function" then
						local ok_f, fval = pcall(wave_db.get_endless_early_wave_reward_factor, wave_db)
						if ok_f and finite_num(fval) then
							factor = fval
						end
					end
				end
				early_call_gold = math.ceil(rem_round * rate * factor)
			end
		end

		return {
			ready = true,
			wave_number = wave_num,
			paths = paths_list,
			has_flying = has_flying,
			countdown_sec = countdown_sec,
			early_call_gold = early_call_gold,
			enemies = named_enemies,
		}
	end

	local function collect_paths(store)
		local path_db = safe_require("path_db")
		local paths = {}
		if type(path_db) ~= "table" or type(path_db.paths) ~= "table" then
			return paths
		end
		local tunnels = collect_tunnels(store)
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
			local last = path_db.path_end_node and path_db.path_end_node[pi]
			if last then node_count = math.min(node_count, last) end
			local next_pi = path_db.path_connections and path_db.path_connections[pi]
			local tunnel = tunnels[pi]
			if next_pi and tunnel and tunnel.place_pi == next_pi then
				node_count = math.min(node_count, tunnel.pick_ni or (node_count - 1))
			end
			-- Don't draw a bridge across a portal. The distance still includes
			-- the rest of the route and any speed-adjusted tunnel transit.
			local remaining = next_pi and compute_enemy_eta_sec(path_db, {pi=pi, ni=node_count}, 1, tunnels)
			-- Keep every bend and the off-screen approach for geometry. Only
			-- the renderer uses start_node to frame the visible battlefield.
			local waypoints = {}
			for ni = 1, node_count do
				local pt = main_nodes[ni]
				waypoints[ni] = { ni = ni, x = round2(pt.x), y = round2(pt.y) }
			end
			local start_pos = (#waypoints > 0) and { x = waypoints[1].x, y = waypoints[1].y } or nil
			local exit_pos = (#waypoints > 0) and { x = waypoints[#waypoints].x, y = waypoints[#waypoints].y } or nil
			table.insert(paths, {
				path_index = pi,
				active = active,
				node_count = node_count,
				start_node = (path_db.path_start_node and path_db.path_start_node[pi]) or 1,
				next_path_index = next_pi,
				remaining_after_path_px = remaining,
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

	-- Track the wallet at each native debit/credit boundary. Never infer a
	-- reward from a positive remainder or write an adjustment to the store.
	local function expect_debit(target)
		local p = purchase
		if p.target or type(target) ~= "table" or p.store.player_gold ~= p.balance then
			p.invalid = true
			return
		end
		p.target = target
		p.balance = p.balance - p.price
	end

	local function enemy_income(e, amount, credited)
		local p = purchase
		if not p then return end
		local gold = type(e) == "table" and type(e.enemy) == "table" and finite_num(e.enemy.gold)
		if not credited then amount = gold end
		if not gold or amount ~= gold or amount < 0 or amount % 1 ~= 0
			or p.store.entities[e.id] ~= e or p.seen[e]
			or p.store.player_gold ~= p.balance + (credited and amount or 0) then
			p.invalid = true
			return
		end
		p.seen[e] = true
		p.income = p.income + amount
		p.balance = p.balance + amount
	end

	local function register_battle_signals()
		if M.signals_registered then
			return
		end
		local sig = safe_require("hump.signal")
		if type(sig) ~= "table" or type(sig.register) ~= "function" then
			return
		end

		local function bind_sig(name, fn)
			if type(sig.remove) == "function" and M._signal_handlers[name] ~= nil then
				pcall(sig.remove, name, M._signal_handlers[name])
			end
			M._signal_handlers[name] = fn
			sig.register(name, fn)
		end

		-- KR1–3 systems.lua:797 emits the replacement pair before charging
		-- the build template, upgrade or blocked holder at line 809.
		bind_sig("tower-upgraded", function(new, old)
			if purchase and old == purchase.source then expect_debit(new) end
		end)

		-- health:1141–1142 credits the wallet first. goal_line:1478–1480
		-- signals first, then credits the same enemy.gold without a kill signal.
		bind_sig("got-enemy-gold", function(e, amount)
			enemy_income(e, amount, true)
		end)

		bind_sig("enemy-reached-goal", function(e)
			local ok, err = pcall(function()
				local g = get_live_game()
				if not g then
					return
				end
				local store = g.store
				enemy_income(e, nil, false)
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
				local ready, air = list_usable_ability_ids(g)
				local leak_payload = {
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
					ready_abilities = ready,
					ready_air_abilities = flying and air or nil,
				}
				push_event("enemy_leaked", leak_payload, g)
				local prev_ll = M.tracker.life_lost_pending
				M.tracker.life_lost_pending = {
					lives_lost = (prev_ll and prev_ll.lives_lost or 0) + cost,
					lives_after = lives_after,
					template_name = leak_payload.template_name,
					path_index = leak_payload.path_index,
				}
			end)
			if not ok then log_msg("error", "enemy-reached-goal: %s", tostring(err)) end
		end)

		bind_sig("game-victory", function(store)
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

		bind_sig("game-defeat", function(store)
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

		bind_sig("tower-removed", function(old_tower, new_holder)
			pcall(function()
				local g = get_live_game()
				if not g or type(old_tower) ~= "table" or type(old_tower.tower) ~= "table" then
					return
				end
				local hk = tostring(old_tower.tower.holder_id or old_tower.id)
				M.tracker.blocked_towers[hk] = nil
				-- Verified in all/systems.lua P#17 L713-752: tower-removed fires for both sell and destroy.
				-- Filter strictly on destroy == true and sell ~= true so player sell_tower never triggers tower_destroyed.
				if old_tower.tower.destroy == true and old_tower.tower.sell ~= true then
					local payload = {
						tower_id = old_tower.id,
						holder_id = old_tower.tower.holder_id,
						template_name = old_tower.template_name,
						type = old_tower.tower.type,
						level = finite_num(old_tower.tower.level),
						spent = finite_num(old_tower.tower.spent) or 0,
						new_holder_id = (type(new_holder) == "table" and new_holder.id) or nil,
					}
					push_event("tower_destroyed", payload, g)
					M.tracker.tower_destroyed_pending = payload
				end
			end)
		end)

		-- Verified in all/script_utils.lua SU.hero_level_up L667 (identical across KR1/KR2/KR3).
		bind_sig("hero-level-increased", function(hero_ent)
			pcall(function()
				local g = get_live_game()
				if not g or not is_in_active_battle(g) then
					return
				end
				record_hero_level_up(hero_ent, g, true)
			end)
		end)

		M.signals_registered = true
	end

	local function snapshot_active_paths()
		local path_db = safe_require("path_db")
		if type(path_db) ~= "table" or type(path_db.paths) ~= "table" then
			return nil
		end
		local snap = {}
		for pi = 1, #path_db.paths do
			local active = true
			if type(path_db.is_path_active) == "function" then
				local ok, v = pcall(path_db.is_path_active, path_db, pi)
				if ok then
					active = (v == true)
				end
			end
			snap[pi] = active
		end
		return snap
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
			local cur_wave = finite_num(store.wave_group_number) or 0
			M.tracker.last_wave_number = cur_wave
			M.tracker.last_lives = finite_num(store.lives)
			M.tracker.last_wave_ready_idx = math.max(1, cur_wave)
			M.tracker.active_paths = snapshot_active_paths()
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

	-- A client can see a popup, outcome or manual pause before the next update.
	-- Disarm the same private switches on that read as on a normal frame poll.
	function Orders.prune(g)
		local scope = Orders.scope
		if not scope then return end
		if not Orders.same_battle(scope, g) or get_active_slot_idx() ~= 3 or is_notification_open(g)
			or is_pause_menu_open(g) or is_gui_hidden(g)
			or (scope.phase == "running" and g.store.paused)
			or (scope.guarded and scope.phase ~= "running" and not g.store.paused) then
			Orders.clear()
		end
	end

	-- Polls telemetry events (lives delta fallback, wave transitions, path activation, build completion,
	-- tower blocking/destruction, hero death/revive, next-wave readiness) and evaluates all auto-pause triggers.
	local function poll_events_and_auto_pause(g, settling, stepped)
		if M._microstep_depth > 0 and not settling then
			return
		end
		if not is_in_active_battle(g) then
			Orders.clear()
			M.tracker.life_lost_pending = nil
			M.tracker.tower_destroyed_pending = nil
			return
		end
		Orders.prune(g)
		local store = g.store
		local wait = M.tracker.queue_wait
		local retreat, reinforcements = M.tracker.retreat, M.tracker.reinforcements
		local watch = retreat or reinforcements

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
				local prev_ll = M.tracker.life_lost_pending
				M.tracker.life_lost_pending = {
					lives_lost = (prev_ll and prev_ll.lives_lost or 0) + delta,
					lives_after = cur_lives,
					template_name = (prev_ll and prev_ll.template_name) or "unknown_lives_drop",
					path_index = prev_ll and prev_ll.path_index or nil,
				}
			end
			M.tracker.last_lives = cur_lives
		end
		local life_lost_hit = M.tracker.life_lost_pending
		M.tracker.life_lost_pending = nil
		local tower_destroyed_hit = M.tracker.tower_destroyed_pending
		M.tracker.tower_destroyed_pending = nil

		-- Track built-tower blocking transitions (edge-triggered: 0 -> >0 or new blocker mod ID, never per-frame spam)
		local tower_blocked_hit = nil
		if type(store.entities) == "table" then
			local blockers_by_tower = collect_tower_blockers(store)
			local seen_blocked = {}
			for _, e in pairs(store.entities) do
				if type(e) == "table" and type(e.tower) == "table" and e.tower_holder == nil then
					local hk = tostring(e.tower.holder_id or e.id)
					if e.tower.blocked == true then
						seen_blocked[hk] = true
						local binfo, id_set = build_tower_block_info(e, store, blockers_by_tower[e.id])
						local bcnt = (binfo and binfo.block_count) or 1
						local prev = M.tracker.blocked_towers[hk]
						local has_new_id = false
						if prev ~= nil and type(prev.ids) == "table" then
							for mid, _ in pairs(id_set) do
								if not prev.ids[mid] then
									has_new_id = true
									break
								end
							end
						end
						local is_new_block = (prev == nil) or has_new_id or (bcnt > (prev.count or 0))
						M.tracker.blocked_towers[hk] = { count = bcnt, ids = id_set }
						if is_new_block then
							local detail = {
								tower_id = e.id,
								holder_id = e.tower.holder_id,
								template_name = e.template_name,
								type = e.tower.type,
								level = finite_num(e.tower.level),
								block_info = binfo,
							}
							push_event("tower_blocked", detail, g)
							if not tower_blocked_hit then
								tower_blocked_hit = detail
							end
						end
					end
				end
			end
			for hk, _ in pairs(M.tracker.blocked_towers) do
				if not seen_blocked[hk] then
					M.tracker.blocked_towers[hk] = nil
				end
			end
		end

		-- Track wave transitions even if auto_pause is disabled
		local wave_just_started = nil
		local cur_wave = finite_num(store.wave_group_number) or 0
		if cur_wave > (M.tracker.last_wave_number or 0) then
			M.tracker.last_wave_number = cur_wave
			wave_just_started = cur_wave
			push_event("wave_start", { wave = cur_wave, gold = finite_num(store.player_gold) or 0 }, g)
		end

		-- Track dynamic path activation mid-battle (all/path_db.lua activate_path emits no signal)
		local path_activated_hit = nil
		local path_db = safe_require("path_db")
		if type(path_db) == "table" and type(path_db.paths) == "table" then
			if M.tracker.active_paths == nil then
				M.tracker.active_paths = snapshot_active_paths()
			else
				for pi = 1, #path_db.paths do
					local now_active = true
					if type(path_db.is_path_active) == "function" then
						local ok_a, v = pcall(path_db.is_path_active, path_db, pi)
						if ok_a then
							now_active = (v == true)
						end
					end
					local prev_active = M.tracker.active_paths[pi]
					if prev_active == false and now_active == true then
						M.tracker.active_paths[pi] = true
						local detail = { path_index = pi, recompute_topology = true }
						push_event("path_activated", detail, g)
						if not path_activated_hit then
							path_activated_hit = detail
						end
					elseif prev_active == nil or prev_active ~= now_active then
						M.tracker.active_paths[pi] = now_active
					end
				end
			end
		end

		-- Track next_wave_ready edge transition (once per wave_idx > 1; never misfires on Wave 0)
		local next_wave_ready_hit = nil
		if store.waves_finished ~= true and store.next_wave_group_ready ~= nil and store.next_wave_group_ready ~= false then
			local rw = store.next_wave_group_ready
			local ready_idx = (type(rw) == "table" and finite_num(rw.group_idx)) or (cur_wave + 1)
			if ready_idx > 1 and ready_idx > (M.tracker.last_wave_ready_idx or 1) then
				M.tracker.last_wave_ready_idx = ready_idx
				local preview = collect_next_wave_preview(store)
				local detail = {
					wave_number = ready_idx,
					paths = preview and preview.paths or {},
					early_call_gold = preview and preview.early_call_gold or 0,
				}
				push_event("next_wave_ready", detail, g)
				next_wave_ready_hit = detail
			end
		end

		-- Track build_animation -> completed tower transition (edge-triggered)
		local build_complete_hit = nil
		if type(store.entities) == "table" then
			for _, e in pairs(store.entities) do
				if type(e) == "table" and type(e.tower) == "table" and e.tower.holder_id ~= nil then
					local hk = tostring(e.tower.holder_id)
					if e.tower.type == "build_animation" then
						M.tracker.constructing_holders[hk] = e.build_name or true
					elseif M.tracker.constructing_holders[hk] ~= nil then
						M.tracker.constructing_holders[hk] = nil
						if e.tower_holder == nil then
							local detail = {
								holder_id = e.tower.holder_id,
								tower_id = e.id,
								template_name = e.template_name,
								type = e.tower.type,
								level = finite_num(e.tower.level),
							}
							push_event("build_complete", detail, g)
							if not build_complete_hit and (not wait or not wait.borrowed or wait.holder == hk) then
								build_complete_hit = detail
							end
						end
					end
				end
			end
		end

		local hero_just_died = nil
		local hero_low_hp_hit = nil
		local hero_ready_hit = nil
		local hero_level_up_hit = M.tracker.hero_level_up_pending
		M.tracker.hero_level_up_pending = nil
		local low_hp_thresh = finite_num(M.auto_pause.hero_low_hp) or 0
		local poll_now_ts = finite_num(store.tick_ts) or 0
		local enemies_alive = has_alive_enemies(store)
		local heroes = collect_hero_entities(g)
		for _, h in ipairs(heroes) do
			local hid = h.id
			-- Clones (e.g. KR3 hero_durax_clone) expire naturally and must not fire hero_died/hero_ready/level_up.
			if hid ~= nil and type(h.health) == "table" and not is_hero_clone(h) then
				local is_dead = (h.health.dead == true)
				xp_gap(g, h, enemies_alive, poll_now_ts)
				local state, evidence = classify_hero_state(h, store, poll_now_ts)
				track_hero_activity(g, h, enemies_alive, poll_now_ts, state, evidence)
				local prev_dead = M.tracker.hero_dead_state[hid]
				if prev_dead == nil then
					M.tracker.hero_dead_state[hid] = is_dead
					if is_dead then
						M.tracker.hero_ready_armed[hid] = nil
						M.tracker.hero_idle_since[hid] = nil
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
					M.tracker.hero_ready_armed[hid] = nil
					M.tracker.hero_idle_since[hid] = nil
					hero_just_died = { hero_id = hid, template_name = h.template_name }
					push_event("hero_died", {
						hero_id = hid,
						template_name = h.template_name,
						pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
					}, g)
				elseif prev_dead and (not is_dead) then
					M.tracker.hero_dead_state[hid] = false
					M.tracker.hero_low_hp_alerted[hid] = nil
					M.tracker.hero_ready_armed[hid] = nil
					M.tracker.hero_idle_since[hid] = nil
					push_event("hero_revived", { hero_id = hid, template_name = h.template_name }, g)
				end

				-- Polling fallback for hero_level_up (idempotent with hero-level-increased signal)
				local lu_ev = record_hero_level_up(h, g, false)
				if lu_ev ~= nil and hero_level_up_hit == nil then
					hero_level_up_hit = lu_ev
				end

				if not is_dead then
					local hp = finite_num(h.health.hp)
					local hp_max = finite_num(h.health.hp_max)
					if hp ~= nil and hp_max ~= nil and hp_max > 0 then
						local ratio = hp / hp_max
						-- Single-shot hero_ready latch: arm ONLY below 0.45, fire once on first recovery >= 0.85
						if ratio < 0.45 then
							M.tracker.hero_ready_armed[hid] = true
						elseif ratio >= 0.85 and M.tracker.hero_ready_armed[hid] == true then
							M.tracker.hero_ready_armed[hid] = nil
							local r_detail = {
								hero_id = hid,
								template_name = h.template_name,
								hp = round2(hp),
								hp_max = round2(hp_max),
								hp_ratio = round2(ratio),
								pos = type(h.pos) == "table" and { x = round2(h.pos.x), y = round2(h.pos.y) } or nil,
							}
							push_event("hero_ready", r_detail, g)
							if not hero_ready_hit then
								hero_ready_hit = r_detail
							end
						end

						if low_hp_thresh > 0 then
							if ratio <= low_hp_thresh then
								if not M.tracker.hero_low_hp_alerted[hid] then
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
		end

		-- Re-arm gold_threshold once gold drops below threshold
		local cur_gold = finite_num(store.player_gold) or 0
		local gold_thresh = finite_num(M.auto_pause.gold_threshold) or 0
		if gold_thresh > 0 and cur_gold < gold_thresh then
			M.tracker.gold_threshold_armed = true
		end

		-- Evaluate auto-pause triggers only when enabled and currently unpaused
		if not M.auto_pause.enabled or get_active_slot_idx() ~= 3 then
			return
		end
		if store.paused == true and not settling then
			-- Paused actions can remove or disable a threat. Release stale
			-- latches without consuming any alert before resume.
			if M.auto_pause.leak_danger and next(M.tracker.leak_tracks) and store.entities then
				poll_leaks(store, path_db, M.auto_pause)
			end
			M.tracker.was_paused = true
			return
		end

		local now_tick_ts = finite_num(store.tick_ts) or 0
		if not settling and (M.tracker.was_paused or M.tracker.run_start_tick_ts == nil) then
			M.tracker.run_start_tick_ts = now_tick_ts
			M.tracker.was_paused = false
		end

		-- Preserve first-match priority. Record other simultaneous matches without
		-- consuming any edge/latch the original early exit would have skipped.
		local trigger_reason, trigger_detail, others
		local function hit(reason, detail)
			if not detail then return false end
			if settling then
				-- Native settlement ticks can expose a leak even without a
				-- signal. Preserve the original pause and veto further writes.
				local conflicts = M.tracker.other_pause_reasons or {}
				for _,r in ipairs(conflicts) do if r == reason then return false end end
				conflicts[#conflicts + 1] = reason
				M.tracker.other_pause_reasons = conflicts
				return false
			end
			if not trigger_reason then
				trigger_reason, trigger_detail = reason, detail
				return true
			end
			others = others or {}
			others[#others + 1] = reason
			return false
		end

		local cfg = M.auto_pause
		hit("life_lost", cfg.life_lost and life_lost_hit)
		hit("tower_destroyed", cfg.tower_destroyed and tower_destroyed_hit)
		hit("tower_blocked", cfg.tower_blocked and tower_blocked_hit)
		hit("wave_start", cfg.wave_start and wave_just_started and { wave = wave_just_started })
		hit("path_activated", cfg.path_activated and path_activated_hit)
		hit("hero_died", cfg.hero_died and hero_just_died)
		local watch_error
		if retreat and not retreat.spec.done then
			local ok, failure = pcall(Retreat.poll, store, retreat, hero_just_died, hit)
			if not ok then watch_error = tostring(failure) end
		elseif hit("hero_low_hp", hero_low_hp_hit) then
			M.tracker.hero_low_hp_alerted[hero_low_hp_hit.hero_id] = true
		end
		hit("hero_ready", cfg.hero_ready and hero_ready_hit)
		hit("hero_level_up", cfg.hero_level_up and hero_level_up_hit)

		if (cfg.new_enemy_type or cfg.leak_danger) and type(store.entities) == "table" then
			local consume_edges = not settling and not trigger_reason
			-- A guard may veto a cast on the same paused frame. It must not
			-- advance native alarm history. Real simulation ticks still do.
			local peek = settling and not stepped
			local best_leak = cfg.leak_danger and poll_leaks(store, path_db, cfg, peek)
			local new_type = nil

			for _, e in pairs(store.entities) do
				if type(e) == "table" and e.enemy ~= nil then
					local dead = (type(e.health) == "table" and e.health.dead == true)
					if not dead then
						local tname = e.template_name
						if type(tname) == "string" then
							if not new_type and M.auto_pause.new_enemy_type and not M.tracker.seen_enemy_types[tname] then
								new_type = { template_name = tname, enemy_id = e.id }
							end
							if consume_edges then
								M.tracker.seen_enemy_types[tname] = true
							end
						end
					end
				end
			end
			hit("new_enemy_type", new_type)
			if best_leak and hit("leak_danger", {
				enemy_id = best_leak.id, template_name = best_leak.name,
				path_index = best_leak.pi, nodes_to_goal = best_leak.n,
				tier = best_leak.tier == 2 and "critical" or "warning",
				eta_sec = best_leak.eta,
				aa_window_sec = best_leak.window,
				flying = best_leak.flying, effective_speed = round2(best_leak.speed),
			}) then
				-- A stun can expire for a whole pack on the same tick. Consume
				-- only peers that this stop represents, leaving other lanes,
				-- flight classes and escalation levels pending.
				for _, row in pairs(M.tracker.leak_tracks) do
					if row.pi == best_leak.pi and row.flying == best_leak.flying and row.tier == best_leak.tier then
						acknowledge_leak(row, cfg)
					end
				end
				best_leak.reported = best_leak.tier
				local lane = M.tracker.leak_alert_tier[best_leak.pi] or {}
				M.tracker.leak_alert_tier[best_leak.pi] = lane
				local group = lane[best_leak.flying] or {}
				lane[best_leak.flying] = group
				for tier=1,best_leak.tier do group[tier] = best_leak end
			end
		end

		hit("next_wave_ready", cfg.next_wave_ready and next_wave_ready_hit)
		hit("build_complete", cfg.build_complete and build_complete_hit)
		-- Zero stays disabled for ordinary callers. A quoted free purchase
		-- with zero reserve still needs one guarded wakeup.
		if (gold_thresh > 0 or (wait and wait.funds)) and M.tracker.gold_threshold_armed and cur_gold >= gold_thresh
			and hit("gold_threshold", { gold = cur_gold, threshold = gold_thresh }) then
			M.tracker.gold_threshold_armed = false
		end
		local max_run = finite_num(cfg.max_run_seconds) or 0
		local elapsed = now_tick_ts - (M.tracker.run_start_tick_ts or now_tick_ts)
		if max_run > 0 and elapsed >= max_run then
			hit("max_run_seconds", { elapsed_sim_seconds = round2(elapsed), limit = max_run })
		end
		-- Keep every native alert (including leak acknowledgement) ahead of
		-- this private wakeup. A simultaneous unowned alert vetoes all writes.
		if reinforcements and not watch_error then
			local ok, failure = pcall(Reinforce.poll, g, reinforcements, hit)
			if not ok then watch_error = tostring(failure) end
		end
		if watch_error then
			-- Retire authority, but still commit the native alarms collected
			-- above and service sockets on this same update.
			Orders.clear_watches()
			local detail = {code="WATCH_ERROR", message=watch_error}
			M.tracker.watch_failure = {owner=watch.owner, detail=detail}
			hit("standing_order_error", detail)
		end

		if trigger_reason and get_active_slot_idx() == 3 then
			M.tracker.queue_stop = end_queue_wait()
			if retreat then retreat.running = false end
			if reinforcements then reinforcements.running = false end
			if Orders.scope and Orders.scope.guarded and not Orders.scope.failed then
				Orders.scope.phase = "stopped"
			else
				Orders.scope = nil
			end
			store.paused = true
			M.tracker.was_paused = true
			M.tracker.other_pause_reasons = others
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

	Orders.sample = poll_events_and_auto_pause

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
			leak_critical_nodes = M.auto_pause.leak_critical_nodes,
			leak_danger_eta = M.auto_pause.leak_danger_eta,
			leak_critical_eta = M.auto_pause.leak_critical_eta,
			max_run_seconds = M.auto_pause.max_run_seconds,
			gold_threshold = M.auto_pause.gold_threshold,
			hero_low_hp = M.auto_pause.hero_low_hp,
			hero_died = M.auto_pause.hero_died,
			hero_ready = M.auto_pause.hero_ready,
			hero_level_up = M.auto_pause.hero_level_up,
			life_lost = M.auto_pause.life_lost,
			tower_blocked = M.auto_pause.tower_blocked,
			tower_destroyed = M.auto_pause.tower_destroyed,
			next_wave_ready = M.auto_pause.next_wave_ready,
			path_activated = M.auto_pause.path_activated,
			build_complete = M.auto_pause.build_complete,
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

	-- Verified against all/constants.lua (SHA256 41574108be63) & all/systems.lua P#3 (SHA256 61456985c3c9).
	local function resolve_mode_info(store)
		local lm = (type(store) == "table") and store.level_mode or nil
		local m_campaign = finite_num(rawget(_G, "GAME_MODE_CAMPAIGN")) or 1
		local m_heroic = finite_num(rawget(_G, "GAME_MODE_HEROIC")) or 2
		local m_iron = finite_num(rawget(_G, "GAME_MODE_IRON")) or 3
		local m_endless = finite_num(rawget(_G, "GAME_MODE_ENDLESS")) or 4
		if lm == m_campaign then
			return "campaign", 20
		elseif lm == m_heroic then
			return "heroic", 1
		elseif lm == m_iron then
			return "iron", 1
		elseif lm == m_endless then
			local lives_max = 10
			local wave_db = safe_require("wave_db")
			if type(wave_db) == "table" and type(wave_db.initial_lives) == "function" then
				local ok_l, v = pcall(wave_db.initial_lives, wave_db)
				if ok_l and finite_num(v) ~= nil then
					lives_max = finite_num(v)
				end
			end
			return "endless", lives_max
		end
		return "unknown", nil
	end

	-- Verified against kr1/kr2/kr3 upgrades.lua & all/systems.lua P#3:
	-- KR1/KR2 keys: archers, barracks, mages, engineers, rain, reinforcements
	-- KR3 keys:     archers, barracks, mages, rocks, thunder, reinforcements
	-- Effective level = min(raw, cap) when cap ~= nil; uncapped when cap == nil; 0 when cap == 0.
	local function collect_upgrades_info(store)
		local upg = safe_require("upgrades")
		local raw_tbl = (type(upg) == "table" and type(upg.levels) == "table") and upg.levels or nil
		if raw_tbl == nil then
			local storage = safe_require("storage")
			if type(storage) == "table" and type(storage.load_slot) == "function" then
				local ok_s, slot = pcall(storage.load_slot, storage, nil, true)
				if ok_s and type(slot) == "table" and type(slot.upgrades) == "table" then
					raw_tbl = slot.upgrades
				end
			end
		end
		if type(raw_tbl) ~= "table" then
			return nil
		end

		local order = {}
		local seen = {}
		if type(upg) == "table" and type(upg.display_order) == "table" then
			for _, k in ipairs(upg.display_order) do
				if type(k) == "string" and not seen[k] and finite_num(raw_tbl[k]) ~= nil then
					seen[k] = true
					table.insert(order, k)
				end
			end
		end
		local extra_keys = {}
		for k, v in pairs(raw_tbl) do
			if type(k) == "string" and not seen[k] and finite_num(v) ~= nil then
				seen[k] = true
				table.insert(extra_keys, k)
			end
		end
		table.sort(extra_keys)
		for _, k in ipairs(extra_keys) do
			table.insert(order, k)
		end
		if #order == 0 then
			return nil
		end

		local level_cap = (type(store) == "table" and type(store.level) == "table")
			and finite_num(store.level.max_upgrade_level) or nil
		local upg_cap = (type(upg) == "table") and finite_num(upg.max_level) or nil
		local cap = (level_cap ~= nil) and level_cap or upg_cap
		local cap_int = (cap ~= nil) and math.max(0, math.floor(cap)) or nil

		local raw_out = {}
		local eff_out = {}
		local capped = {}
		for _, k in ipairs(order) do
			local rv = math.max(0, math.floor(finite_num(raw_tbl[k]) or 0))
			local ev = rv
			if cap_int ~= nil then
				ev = math.min(rv, cap_int)
			end
			raw_out[k] = rv
			eff_out[k] = ev
			if ev < rv then
				table.insert(capped, k)
			end
		end

		return {
			cap = cap_int,
			order = order,
			raw = raw_out,
			effective = eff_out,
			capped = capped,
		}
	end

	-- Dynamically derives base tower family availability & max unlocked tier from
	-- data.tower_menus_data + entity_db + store.level.locked_towers (zero hardcoded tower enums).
	local function collect_tower_families(store)
		local tower_menus = safe_require("data.tower_menus_data")
		if type(tower_menus) ~= "table" or type(tower_menus.holder) ~= "table" or type(tower_menus.holder[1]) ~= "table" then
			return nil
		end
		local entity_db = safe_require("entity_db")

		local function extract_upgrades(items)
			local list = {}
			if type(items) ~= "table" then
				return list
			end
			for _, it in ipairs(items) do
				if type(it) == "table" and it.action == "tw_upgrade" and type(it.action_arg) == "string" then
					local _, target_name = resolve_upgrade_price(entity_db, it.action_arg)
					table.insert(list, { arg = it.action_arg, target = target_name or it.action_arg })
				end
			end
			return list
		end

		local families = {}
		local seen_family = {}
		for _, base in ipairs(extract_upgrades(tower_menus.holder[1])) do
			local build_tpl = base.arg
			local l1_target = base.target
			local family = nil
			if entity_db and type(entity_db.get_template) == "function" then
				local ok_t, l1_tpl = pcall(entity_db.get_template, entity_db, l1_target)
				if ok_t and type(l1_tpl) == "table" and type(l1_tpl.tower) == "table"
					and type(l1_tpl.tower.type) == "string" and #l1_tpl.tower.type > 0 then
					family = l1_tpl.tower.type
				end
			end
			if not family then
				if string.sub(build_tpl, 1, 12) == "tower_build_" then
					family = string.sub(build_tpl, 13)
				else
					family = build_tpl
				end
			end
			if not seen_family[family] then
				seen_family[family] = true
				local l1_fallback = "tower_" .. family .. "_1"
				local base_locked = is_tower_locked(store, build_tpl, l1_target)
					or is_tower_locked(store, l1_fallback, nil)
				if base_locked then
					table.insert(families, {
						family = family,
						build_template = build_tpl,
						allowed = false,
						max_tier = 0,
					})
				else
					local entry = {
						family = family,
						build_template = build_tpl,
						allowed = true,
					}
					local fmenu = tower_menus[family]
					if type(fmenu) == "table" and type(fmenu[1]) == "table" then
						local max_tier = 1
						local l1_upgs = extract_upgrades(fmenu[1])
						local has_l2 = false
						for _, u in ipairs(l1_upgs) do
							if not is_tower_locked(store, u.arg, u.target) then
								has_l2 = true
								break
							end
						end
						if has_l2 then
							max_tier = 2
							if type(fmenu[2]) == "table" then
								local has_l3 = false
								for _, u in ipairs(extract_upgrades(fmenu[2])) do
									if not is_tower_locked(store, u.arg, u.target) then
										has_l3 = true
										break
									end
								end
								if has_l3 then
									max_tier = 3
									if type(fmenu[3]) == "table" then
										local allowed_specs = {}
										local locked_specs = {}
										for _, u in ipairs(extract_upgrades(fmenu[3])) do
											local sname = u.target or u.arg
											if is_tower_locked(store, u.arg, u.target) then
												table.insert(locked_specs, sname)
											else
												table.insert(allowed_specs, sname)
											end
										end
										if #allowed_specs > 0 then
											max_tier = 4
											entry.allowed_specializations = allowed_specs
										end
										if #locked_specs > 0 then
											entry.locked_specializations = locked_specs
										end
									end
								end
							end
						end
						entry.max_tier = max_tier
					end
					table.insert(families, entry)
				end
			end
		end

		if #families == 0 then
			return nil
		end
		return families
	end

	local collect_hero_positions
	local function handle_get_state(params)
		params = type(params) == "table" and params or {}
		local allow_wave_peek = (params.allow_wave_peek == true)
		local g = get_live_game()
		sync_battle_tracker(g)
		Orders.prune(g)

		local slot_idx = get_active_slot_idx()
		local in_battle = is_in_active_battle(g)
		local data = {
			game = get_game_id(),
			screen = get_screen_name(),
			in_battle = in_battle,
			guarded_purchases = params.purchase_probe == true and true or nil,
			simulation_ts = (params.order_probe == true or params.purchase_probe == true
				or params.retreat_probe or params.reinforcement_probe)
				and g and finite_num(g.store.tick_ts) or nil,
			active_slot_idx = slot_idx,
			slot_1_protected = (slot_idx == 1),
			paused = (g and type(g.store) == "table" and g.store.paused == true) or false,
			pause_menu_open = is_pause_menu_open(g),
			notification_open = is_notification_open(g),
			gui_hidden = is_gui_hidden(g),
			event_seq = M.event_log.next_seq - 1,
			event_epoch = M.event_log.epoch,
			dropped_events = M.event_log.dropped > 0 and M.event_log.dropped or nil,
			other_pause_reasons = M.tracker.other_pause_reasons,
			last_auto_pause = M.tracker.last_auto_pause,
			auto_pause_config = get_auto_pause_config_copy(),
		}

		if g and type(g.store) == "table" then
			local store = g.store
			local locked_list = collect_locked_towers_list(store)
			local mode_name, lives_max = resolve_mode_info(store)
			local upgrades_info = collect_upgrades_info(store)
			local tower_families = collect_tower_families(store)
			local battle_info = {
				level_idx = store.level_idx,
				level_mode = store.level_mode,
				mode_name = mode_name,
				level_difficulty = store.level_difficulty,
				max_upgrade_level = (type(store.level) == "table") and finite_num(store.level.max_upgrade_level) or nil,
				locked_towers = locked_list,
				hero_enabled = not (type(store.level) == "table" and store.level.locked_hero == true),
				wave_group_number = finite_num(store.wave_group_number) or 0,
				wave_group_total = finite_num(store.wave_group_total) or 0,
				waves_finished = (store.waves_finished == true),
				next_wave_group_ready = (store.next_wave_group_ready ~= nil and store.next_wave_group_ready ~= false),
				next_wave = collect_next_wave_preview(store),
				lives = finite_num(store.lives) or 0,
				lives_max = lives_max,
				gold = finite_num(store.player_gold) or 0,
				score = finite_num(store.player_score) or 0,
				tick = finite_num(store.tick) or 0,
				tick_ts = round2(store.tick_ts) or 0,
				tick_length = finite_num(store.tick_length),
				game_outcome = serialize_game_outcome(store.game_outcome),
			}
			if upgrades_info ~= nil then
				battle_info.upgrades = upgrades_info
			end
			if tower_families ~= nil then
				battle_info.tower_families = tower_families
			end
			data.battle = battle_info
			data.enemies = collect_enemies(store)
			-- execute's intermediate polls only sample the blackbox. Return fresh
			-- geometry on the stopping frame, including popups and battle changes.
			local running_poll = params.poll_epoch == data.event_epoch and in_battle
				and not (data.paused or data.pause_menu_open or data.notification_open or store.game_outcome)
			if not running_poll then data.paths = collect_paths(store) end
			local detail
			if params.tower_details == true then
				detail = require_sibling("tower_cards").reader(require("entity_db"), require("data.tower_menus_data"),
					lookup_i18n_msg, params.holder_id, store, data.enemies, not params.cards_only and data.paths)
			end
			data.towers = collect_towers(store, detail)
			data.heroes = collect_heroes(g)
			if M.tracker.watch_failure and (params.retreat_probe == true or params.reinforcement_probe == true) then
				data.standing_order_error = M.tracker.watch_failure.detail
			end
			if params.retreat_probe and in_battle and slot_idx == 3 and data.paused then
				Retreat.probe(g, data, params.retreat_probe)
			end
			if params.reinforcement_probe and in_battle and slot_idx == 3 and data.paused
				and not (data.gui_hidden or data.notification_open or data.pause_menu_open) then
				Reinforce.probe(g, data, params.reinforcement_probe, M.tracker.reinforcements)
			end
			data.abilities = collect_abilities(g, upgrades_info)
			if in_battle and data.paused and not data.gui_hidden and #data.enemies > 0 then
				collect_rain_targets(data)
				collect_ranged_pressure(store, data)
				if slot_idx == 3 and not data.notification_open and not data.pause_menu_open and #data.heroes > 0 then
					collect_hero_positions(store, data)
				end
			end
			local interactables = collect_interactables(store)
			if interactables ~= nil then
				data.interactables = interactables
			end
			if allow_wave_peek then
				data.waves_peek = collect_waves_peek(store)
			end
		end

		return { ok = true, data = data }
	end

	local function handle_get_events(params)
		params = type(params) == "table" and params or {}
		local log = M.event_log
		local since_seq = math.max(0, math.floor(finite_num(params.since_seq) or 0))
		local limit = math.max(1, math.min(EVENT_REPLAY, math.floor(finite_num(params.limit) or 100)))
		if params.event_epoch ~= nil and params.event_epoch ~= log.epoch then
			return err_resp("BATTLE_CHANGED", "Event stream reset during retrieval")
		end
		-- A replay cursor alone never acknowledges delivery.
		if params.ack_seq ~= nil then
			local ack = finite_num(params.ack_seq)
			if params.event_epoch ~= log.epoch or not ack or ack < 0 or ack ~= math.floor(ack)
				or ack > since_seq or ack >= log.next_seq then
				return err_resp("INVALID_PARAMS", "Invalid event acknowledgement")
			end
			log.acked_seq = math.max(log.acked_seq, ack)
			if params.limit == 0 then limit = 0 end -- explicit ACK, no read-ahead
			local keep_from = math.min(log.acked_seq + 1, log.next_seq - EVENT_REPLAY)
			while log.first_seq < keep_from do
				log.items[(log.first_seq - 1) % EVENT_LOG_CAPACITY + 1] = nil
				log.first_seq = log.first_seq + 1
			end
		end
		local out = {}
		local first = math.max(log.first_seq, since_seq + 1)
		for seq = first, math.min(log.next_seq - 1, first + limit - 1) do
			out[#out + 1] = log.items[(seq - 1) % EVENT_LOG_CAPACITY + 1]
		end

		return {
			ok = true,
			data = {
				events = out,
				event_epoch = log.epoch,
				first_seq = log.first_seq,
				last_seq = log.next_seq - 1,
				dropped = log.dropped,
				dropped_events = log.dropped,
			},
		}
	end

	-- A Python observation cannot lock the game thread. Recheck the observed
	-- stop at the write boundary, only for explicitly guarded requests.
	local function matches_frame(g, guard, stepping)
		return type(guard) == "table" and guard.epoch == M.event_log.epoch
			and g.store.paused == true and (stepping or g.store.tick == guard.tick)
			and (stepping or (finite_num(guard.tick_ts) and finite_num(g.store.tick_ts)
				and math.abs(guard.tick_ts - g.store.tick_ts) <= 1e-9))
			and get_active_slot_idx() == 3 and g == get_live_game() and is_in_active_battle(g)
			and guard.event_seq == M.event_log.next_seq - 1
			and not is_notification_open(g) and not is_pause_menu_open(g) and not is_gui_hidden(g)
			and guard.lives == g.store.lives and M.tracker.battle_key == make_battle_key(g.store)
	end

	local function same_reasons(observed, stepping)
		local actual = M.tracker.other_pause_reasons or {}
		if type(observed) ~= "table" or #observed > #actual then return false end
		for i,reason in ipairs(observed) do
			if actual[i] ~= reason then return false end
		end
		for i=#observed+1,#actual do
			local reason = actual[i]
			if not stepping or not ((reason == "hero_low_hp" and M.tracker.retreat and M.tracker.retreat.hit)
				or (reason == "reinforcements_ready" and M.tracker.reinforcements and M.tracker.reinforcements.hit)) then
				return false
			end
		end
		return true
	end

	local function matches_pause(g, guard, stepping, moving, casting)
		local lap = M.tracker.last_auto_pause
		if not matches_frame(g, guard, stepping) or not lap or lap.tick ~= guard.pause_tick then return false end
		if not stepping then
			poll_events_and_auto_pause(g, true)
			if not matches_frame(g, guard) then return false end
		end
		local r, w = M.tracker.retreat, M.tracker.reinforcements
		if guard.retreat and not Retreat.matches(g.store, guard, moving, stepping) then return false end
		if guard.reinforcements and not Reinforce.matches(g, w, guard, casting, moving, stepping) then return false end
		local stop = M.tracker.queue_stop
		if not guard.purchase_queue then
			-- Unblock alone owns no private funding or completion trigger.
			stop = (r or w) and (r or w).stop or {funds=false, borrowed=false, unblock=true}
		end
		if not stop or lap.reason ~= guard.reason or stop.funds ~= guard.gold_stop
			or stop.borrowed ~= guard.build_stop or stop.unblock ~= guard.unblock then return false end
		local function owns(reason)
			return (reason == "gold_threshold" and stop.funds)
				or (reason == "hero_low_hp" and guard.retreat and r.hit ~= nil)
				or (reason == "reinforcements_ready" and guard.reinforcements and w.hit ~= nil)
				or (reason == "build_complete" and stop.borrowed)
				or (reason == "tower_blocked" and guard.unblock == true and M.auto_pause.tower_blocked)
		end
		if not owns(lap.reason) then return false end
		if not same_reasons(guard.other_pause_reasons, stepping) then return false end
		local blocked = lap.reason == "tower_blocked"
		for _,reason in ipairs(M.tracker.other_pause_reasons or {}) do
			if not owns(reason) then return false end
			if reason == "tower_blocked" then blocked = true end
		end
		return not guard.tower_id or blocked
	end
	Orders.can_step = matches_pause

	-- Re-read the exact menu, entity and rank even on a resume. A holder
	-- identifies a location, not permission to act on a replacement entity.
	local function matches_head(store, head)
		if type(head) ~= "table" or type(head.holder_id) ~= "string" then return false end
		local e = store.entities[head.id]
		if not e or not e.tower or e.tower.holder_id ~= head.holder_id or e.template_name ~= head.template_name
			or e.tower.blocked or e.tower.destroy or e.tower.sell or e.tower.upgrade_to then return false end
		if head.build_name then
			return e.tower.type == "build_animation" and e.build_name == head.build_name
		end
		if e.tower.type == "build_animation" or e.tower.level ~= head.level
			or not finite_num(head.price) or head.price < 0 or not finite_num(head.max_price)
			or head.price > head.max_price or not finite_num(head.reserve_gold) or head.reserve_gold < 0 then
			return false
		end
		local tower = serialize_tower(e, store)
		local options
		if head.cmd == "build_tower" and tower.is_holder and not tower.blocked and head.action == "tw_upgrade" then
			options = tower.build_options
		elseif head.cmd == "upgrade_tower" and ((tower.is_holder and tower.blocked and head.action == "tw_unblock")
			or (not tower.is_holder and head.action == "tw_upgrade")) then
			options = tower.upgrade_options
		elseif head.cmd == "buy_tower_power" and not tower.is_holder and head.action == "upgrade_power" then
			options = tower.power_options
		else
			return false
		end
		for _,opt in ipairs(options) do
			if opt.action == head.action and opt.price == head.price then
				if head.cmd == "buy_tower_power" then
					if opt.power == head.power and opt.level == head.power_level and not opt.maxed then return true end
				elseif opt.template == head.template and opt.target_template == head.target_template
					and not is_tower_locked(store, opt.template, opt.target_template) then
					return true
				end
			end
		end
		return false
	end

	local function queue_wait(store, guard)
		local head = guard.head
		if head ~= nil and not matches_head(store, head) then return nil end
		local building = head ~= nil and head.build_name ~= nil
		local funds = head ~= nil and not building
		local borrowed = building and not M.auto_pause.build_complete
		local threshold = funds and head.price + head.reserve_gold or 0
		if guard.borrow_build ~= borrowed or guard.build_complete ~= (building or M.auto_pause.build_complete)
			or threshold ~= guard.gold_threshold or not finite_num(store.player_gold)
			or (funds and not guard.initial and store.player_gold >= threshold) then return nil end
		return {funds=funds, borrowed=borrowed, holder=building and head.holder_id or nil,
			unblock=guard.unblock == true}
	end

	local function handle_set_paused(params, client)
		params = type(params) == "table" and params or {}
		if type(params.paused) ~= "boolean" then
			return err_resp("INVALID_PARAMS", "Field 'paused' must be a boolean")
		end
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_pause_menu = true, allow_gui_hidden = true })
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		local pause_menu_open = is_pause_menu_open(g)
		if (not params.paused) and pause_menu_open then
			return err_resp("PAUSE_MENU_OPEN", "Cannot unpause while native ESC pause menu is open")
		end

		local store = g.store
		local guard = params.pause_guard
		if guard ~= nil then
			if type(guard) ~= "table" or params.paused or guard.epoch ~= M.event_log.epoch or is_notification_open(g) then
				return err_resp("STALE_PAUSE", "Battle or UI changed before advance")
			end
			local remaining = finite_num(guard.max_run_seconds)
			local initial = guard.initial == true and not M.tracker.last_auto_pause
				and not M.tracker.other_pause_reasons and matches_frame(g, guard)
				and (not guard.retreat or Retreat.matches(store, guard))
				and (not guard.reinforcements or Reinforce.matches(g, M.tracker.reinforcements, guard))
			if not (initial or (not guard.initial and matches_pause(g, guard))) or not remaining or remaining <= 0
				or remaining > M.auto_pause.max_run_seconds then
				return err_resp("STALE_PAUSE", "Stop or remaining time changed before resume")
			end
			if initial then
				-- No tick or signal is required for a newly exposed threat.
				-- Only take_block may inherit a lock, and it skips this unpause.
				local risks = {}
				for _,e in pairs(store.entities) do
					if e.tower and not e.tower_holder and e.tower.blocked then
						risks[#risks+1] = "tower_blocked"
						break
					end
				end
				if M.auto_pause.leak_danger and poll_leaks(store, safe_require("path_db"), M.auto_pause, true) then
					risks[#risks+1] = "leak_danger"
				end
				if #risks > 0 then
					return err_resp("STALE_PAUSE", "Unsafe initial advance", {other_pause_reasons=risks})
				end
			end
			if not matches_frame(g, guard) then return err_resp("STALE_PAUSE", "Frame changed during validation") end
			if guard.purchase_queue == true then
				local wait = queue_wait(store, guard)
				if not wait then return err_resp("STALE_PAUSE", "Queue target or quote changed before advance") end
				-- Commit the switches, budget and unpause in this one handler.
				-- Re-arm even an unchanged threshold (including a fresh call).
				wait.owner = client
				M.tracker.queue_wait = wait
				M.tracker.gold_threshold_armed = true
				M.auto_pause.gold_threshold = guard.gold_threshold
				M.auto_pause.build_complete = guard.build_complete
				if wait.holder then M.tracker.constructing_holders[wait.holder] = guard.head.build_name end
			end
			if guard.retreat then
				M.tracker.retreat.running = true
				M.tracker.retreat.hit = nil
			end
			if guard.reinforcements then
				local w = M.tracker.reinforcements
				w.running, w.hit, w.cast = true, nil, nil
			end
			M.auto_pause.max_run_seconds = remaining
			M.tracker.last_auto_pause = nil
			M.tracker.other_pause_reasons = nil
		elseif params.paused or not Orders.owned_by(client) or Orders.scope.phase ~= "configured" then
			-- A manual unpause without an execute configuration owns no run.
			Orders.clear()
		end
		M.tracker.queue_stop = nil
		store.paused = params.paused
		if not params.paused then
			if Orders.scope then Orders.scope.phase = "running" end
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

	local function handle_configure_auto_pause(params, client)
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_pause_menu = true, allow_gui_hidden = true })
		if not ok_w then
			return err_resp(code_w, msg_w)
		end
		if type(params) ~= "table" then
			return err_resp("INVALID_PARAMS", "Params must be a JSON object")
		end
		-- Reset a changed battle before applying this battle's first explicit options.
		sync_battle_tracker(g)
		if params.guard_epoch ~= nil and (params.guard_epoch ~= M.event_log.epoch or is_notification_open(g)) then
			return err_resp("STALE_PAUSE", "Battle or UI changed before configuration")
		end
		local guard = params.queue_guard
		local retreat, reinforcements
		if guard ~= nil and (type(guard) ~= "table" or guard.initial ~= true or guard.epoch ~= params.guard_epoch
			or type(guard.unblock) ~= "boolean" or type(guard.purchase_queue) ~= "boolean"
			or not (guard.unblock or guard.purchase_queue or guard.retreat or guard.reinforcements)) then
			return err_resp("INVALID_PARAMS", "Expected a nonempty standing order configuration")
		end
		if guard then
			local lap = M.tracker.last_auto_pause or {}
			if not matches_frame(g, guard) or guard.previous_reason ~= lap.reason or guard.previous_tick ~= lap.tick
				or not same_reasons(guard.previous_others)
				or (guard.purchase_queue and not guard.take_block and not matches_head(g.store, guard.head)) then
				return err_resp("STALE_PAUSE", "Battle frame or queue head changed before configuration")
			end
			if guard.take_block and (lap.reason ~= "tower_blocked" or lap.tick ~= g.store.tick or params.clear_last
				or not finite_num(g.store.tick_ts)
				or not guard.unblock or not params.tower_blocked or M.tracker.other_pause_reasons) then
				return err_resp("STALE_PAUSE", "Initial tower block is no longer isolated")
			end
			if guard.retreat then
				retreat = Retreat.bind(g, guard, params)
				if not retreat then return err_resp("STALE_PAUSE", "Hero or retreat destination changed") end
			end
			if guard.reinforcements then
				reinforcements = Reinforce.bind(g, guard, params)
				if not reinforcements then return err_resp("STALE_PAUSE", "Reinforcement preconditions changed") end
			end
		end
		Orders.clear()
		local bool_fields = {
			"enabled",
			"wave_start",
			"new_enemy_type",
			"leak_danger",
			"hero_died",
			"hero_ready",
			"hero_level_up",
			"life_lost",
			"tower_blocked",
			"tower_destroyed",
			"next_wave_ready",
			"path_activated",
			"build_complete",
		}
		for _, k in ipairs(bool_fields) do
			if params[k] ~= nil then
				if type(params[k]) ~= "boolean" then
					return err_resp("INVALID_PARAMS", "Field '" .. k .. "' must be a boolean")
				end
				M.auto_pause[k] = params[k]
			end
		end
		for k in pairs(LEAK_DEFAULTS) do
			if params[k] ~= nil then
				local v = finite_num(params[k])
				if not v or v < 0 then
					return err_resp("INVALID_PARAMS", "Field '" .. k .. "' must be a non-negative number")
				end
				M.auto_pause[k] = v
			end
		end
		if params.leak_critical_eta == 0 and params.leak_danger_eta == nil then
			M.auto_pause.leak_danger_eta = 0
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
			if v ~= M.auto_pause.gold_threshold then
				M.auto_pause.gold_threshold = v
				M.tracker.gold_threshold_armed = true
			end
		end
		if params.hero_low_hp ~= nil then
			local v = finite_num(params.hero_low_hp)
			if not v or v < 0 or v >= 1 then
				return err_resp("INVALID_PARAMS", "Field 'hero_low_hp' must be in [0, 1)")
			end
			if v ~= M.auto_pause.hero_low_hp then
				M.auto_pause.hero_low_hp = v
				M.tracker.hero_low_hp_alerted = {}
			end
		end
		if params.clear_last == true then
			M.tracker.last_auto_pause = nil
			M.tracker.other_pause_reasons = nil
		end

		if retreat then retreat.owner = client end
		if reinforcements then reinforcements.owner = client end
		M.tracker.retreat = retreat
		M.tracker.reinforcements = reinforcements
		-- Bind at successful configuration, even for pure unblock (no watch)
		-- and inherited blocks (no initial unpause). Legacy execute needs
		-- only disconnect protection and keeps its existing wire format.
		if guard or (params.enabled and params.clear_last and params.max_run_seconds) then
			Orders.scope = {owner=client, game=g, store=g.store, epoch=M.event_log.epoch, key=make_battle_key(g.store),
				guarded=guard ~= nil, phase=guard and guard.take_block and "stopped" or "configured",
				unblock=guard and guard.unblock, queue=guard and guard.purchase_queue}
		end
		if guard and guard.take_block then
			M.tracker.queue_stop = {owner=client, funds=false, borrowed=false, unblock=true}
			-- No initial unpause here. Settlement polls must charge only this
			-- invocation's click/purchase ticks, starting at the inherited stop.
			M.tracker.run_start_tick_ts = g.store.tick_ts
		elseif is_in_active_battle(g) and not g.store.paused then
			M.tracker.run_start_tick_ts = finite_num(g.store.tick_ts) or 0
			M.tracker.was_paused = false
		end

		return {
			ok = true,
			data = {
				auto_pause_config = get_auto_pause_config_copy(),
				guarded_pause = params.guard_epoch ~= nil and true or nil,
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

	local function guard_purchase(g, params, cmd, price)
		local guard = params.pause_guard
		if guard == nil then return nil end
		local head = type(guard) == "table" and guard.head
		if not matches_pause(g, guard) or guard.purchase_queue ~= true or type(head) ~= "table"
			or head.build_name or cmd ~= head.cmd or params.holder_id ~= head.holder_id
			or params.tower_id ~= head.id or params.template ~= head.template or params.power ~= head.power
			or price ~= head.price or not matches_head(g.store, head) then
			return err_resp("STALE_PAUSE", "Purchase target, price or stop changed")
		end
		if g.store.player_gold < price + head.reserve_gold then
			return err_resp("INSUFFICIENT_GOLD", "Purchase would spend reserved gold")
		end
		if g.store.player_gold ~= guard.gold then
			return err_resp("STALE_PAUSE", "Balance changed before purchase")
		end
		purchase = {store=g.store, source=g.store.entities[head.id], price=price,
			balance=guard.gold, income=0, seen={}}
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

		local refused = guard_purchase(g, params, "build_tower", matched_price)
		if refused then return refused end
		e.tower.upgrade_to = matched_arg
		emit_signal("tower-built", e)

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return store.entities[old_id] == nil
		end)
		local new_e = find_replacement_tower(store, holder_id, old_x, old_y)
		if new_e and type(new_e.tower) == "table" and new_e.tower.type == "build_animation" and holder_id ~= nil then
			M.tracker.constructing_holders[tostring(holder_id)] = new_e.build_name or true
		end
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Tower is currently blocked; unblock it first")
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

		local refused = guard_purchase(g, params, "upgrade_tower", chosen.price)
		if refused then return refused end
		e.tower.upgrade_to = chosen.action_arg
		emit_signal("tower-built", e)

		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return store.entities[old_id] == nil
		end)
		local new_e = find_replacement_tower(store, holder_id, old_x, old_y)
		if new_e and type(new_e.tower) == "table" and new_e.tower.type == "build_animation" and holder_id ~= nil then
			M.tracker.constructing_holders[tostring(holder_id)] = new_e.build_name or true
		end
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Tower is currently blocked; unblock it first")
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

		local refused = guard_purchase(g, params, "buy_tower_power", cost)
		if refused then return refused end
		p.level = cur_level + 1
		p.changed = true
		if purchase then expect_debit(e) end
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Cannot sell a blocked tower; unblock it first")
		end
		if e.tower_holder ~= nil then
			return err_resp("CANNOT_SELL_HOLDER", "Cannot sell an empty tower holder")
		end
		if not menu_allows_sale(e, get_tower_menu_items(e)) then
			return err_resp("CANNOT_SELL_TOWER", "Sale requires can_be_sold and tw_sell in the current menu")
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
		if new_e and type(new_e.tower) == "table" and new_e.tower.type == "build_animation" and holder_id ~= nil then
			M.tracker.constructing_holders[tostring(holder_id)] = new_e.build_name or true
		end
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Cannot set rally point while tower is blocked")
		end
		if type(e.barrack) ~= "table" then
			return err_resp("NOT_A_BARRACK", "Target tower does not support rally points")
		end
		local menu_items = get_tower_menu_items(e)
		local can_rally = evaluate_tower_rally_state(e, menu_items)
		if not can_rally then
			return err_resp("RALLY_UNAVAILABLE", "Tower has no active summonable soldiers to rally yet")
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

	local function validate_hero_move_dest(h, wx, wy, strict)
		local P = safe_require("path_db")
		local GR = safe_require("grid_db")
		local nf_rally = rawget(_G, "NF_RALLY")
		if strict and (type(h.nav_grid) ~= "table" or h.nav_grid.valid_terrains_dest == nil
			or type(GR) ~= "table" or type(GR.cell_is_only) ~= "function"
			or (h.nav_rally.requires_node_nearby and (not nf_rally or type(P) ~= "table"
				or type(P.valid_node_nearby) ~= "function"))) then
			return false, "INVALID_TERRAIN", "Cannot verify hero terrain"
		end
		if h.nav_rally.requires_node_nearby then
			if type(P) == "table" and type(P.valid_node_nearby) == "function" then
				if not P:valid_node_nearby(wx, wy, nil, nf_rally) then
					return false, "INVALID_TERRAIN", "Hero destination has no valid path node nearby", nil
				end
			end
		end
		if type(h.nav_grid) == "table" and h.nav_grid.valid_terrains_dest ~= nil then
			if type(GR) == "table" and type(GR.cell_is_only) == "function" then
				if not GR:cell_is_only(wx, wy, h.nav_grid.valid_terrains_dest) then
					return false, "INVALID_TERRAIN", "Hero destination terrain is invalid", nil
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
			if strict and (type(GR.find_waypoints) ~= "function" or not h.nav_grid.valid_terrains) then
				return false, "UNREACHABLE_TARGET", "Cannot verify hero path"
			end
			if type(GR) == "table" and type(GR.find_waypoints) == "function" then
				local pos, rally = h.pos, h.nav_rally.pos
				local dest, terrain = make_vec(wx, wy), h.nav_grid.valid_terrains
				if strict then
					-- The native cache keys by cell but retains the exact endpoint.
					-- Probes and guarded moves must neither read nor replace that path.
					pos, rally = make_vec(pos.x, pos.y), make_vec(rally.x, rally.y)
					local cache = GR.waypoints_cache
					GR.waypoints_cache = {}
					local ok, result = pcall(GR.find_waypoints, GR, pos, rally, dest, terrain)
					GR.waypoints_cache = cache
					if not ok then error(result, 0) end
					wp = result
				else
					wp = GR:find_waypoints(pos, rally, dest, terrain)
				end
				if not wp or (strict and (type(wp) ~= "table" or type(wp[#wp]) ~= "table"
					or wp[#wp].x ~= wx or wp[#wp].y ~= wy)) then
					return false, "UNREACHABLE_TARGET", "Hero cannot pathfind to destination", nil
				end
			end
		end
		return true, nil, nil, wp
	end

	-- Private pause-only shortlist. Validate the exact coordinates that act
	-- will receive, including pathfinding for moves below a teleport threshold.
	collect_hero_positions = function(store, data)
		-- Match tactics.topology.attack_ellipses, including displaced firing origins.
		local fire = {}
		for _, t in ipairs(data.towers) do
			local pos, offset, radius = t.pos, t.range_offset, t.attack_range
			if t.fire_origin then
				pos, offset, radius = t.fire_origin, nil, t.fire_origin.range
			end
			if not (t.is_holder or t.blocked or t.constructing or t.manual_target)
				and pos and pos.x and pos.y and (radius or 0) > 0 then
				fire[#fire+1] = {
					x = pos.x + (offset and offset.x or 0),
					y = pos.y + (offset and offset.y or 0),
					range = radius,
				}
			end
		end
		if #fire == 0 then return end
		local U = require("utils")
		local function covered(point)
			for _, tower in ipairs(fire) do
				if U.is_inside_ellipse(point, tower, tower.range) then return true end
			end
			return false
		end
		local function candidates(h, row)
			local P, GR = safe_require("path_db"), safe_require("grid_db")
			if not (h.nav_rally and h.nav_grid and h.pos and P and P.valid_node_nearby
				and GR and GR.cell_is_only and GR.find_waypoints) then return end
			local out, checks = {}, 0
			local function offer(x, y, pi, ni)
				if #out >= 16 or checks >= 32 then return end
				for _, p in ipairs(out) do
					if p.x == x and p.y == y then return end
				end
				local travel = vec_dist(x, y, h.pos.x, h.pos.y)
				local profile = row.combat_profile
				if travel < 32 or (travel >= 3 * (profile.move_speed or 0)
					and not (profile.teleport_min_distance and travel > profile.teleport_min_distance)) then return end
				-- Uncovered stretches of road must not spend either budget.
				local point = { x = x, y = y, path_index = pi, ni = ni }
				if not covered(point) then return end
				checks = checks + 1
				if validate_hero_move_dest(h, x, y, true) then
					out[#out+1] = point
				end
			end
			-- Try up to four intersections between blocking positions before
			-- sampling the roads. Off-road points never bypass native validation.
			local reach = row.combat_profile.ranged_range
			if reach and not row.ranged_threat_id then
				local points = {}
				local function add_point(p)
					if #points >= 6 then return end
					for _, q in ipairs(points) do
						if vec_dist(p.x, p.y, q.x, q.y) < 32 then return end
					end
					points[#points+1] = p
				end
				for _, t in ipairs(data.towers) do
					if t.can_rally and t.rally_pos and not (t.is_holder or t.blocked or t.constructing) then
						add_point(t.rally_pos)
					end
				end
				for _, e in ipairs(data.enemies) do
					if e.blocked and e.pos then add_point(e.pos) end
				end
				for i, a in ipairs(points) do
					for j = i+1, #points do
						local b = points[j]
						if checks < 4 and U.is_inside_ellipse(a, b, 2 * reach) then
							offer(round2((a.x+b.x)/2), round2((a.y+b.y)/2))
						end
					end
				end
			end
			local first, moving = {}, {}
			for _, e in ipairs(data.enemies) do
				if e.path_index and e.node_index and (not row.ranged_threat_id or e.id == row.ranged_threat_id) then
					local pi = e.path_index
					first[pi] = math.min(first[pi] or math.huge, e.node_index)
					if not (e.blocked or e.stunned) then moving[pi] = true end
				end
			end
			-- Interleave lanes so one long road cannot monopolize the shortlist.
			local roads, longest = {}, 0
			for _, path in ipairs(data.paths) do
				local pi = path.path_index
				if path.active and first[pi] then
					local road = {}
					-- Spread the bounded shortlist along each road first. Use spare
					-- slots for moving targets projected between the original samples.
					local stride = math.max(1, math.floor(path.node_count / 24))
					local function sample(offset)
						for i = 1 + offset, #path.waypoints - 1, stride do
							local p = path.waypoints[i]
							if p.ni > first[pi] then road[#road+1] = p end
						end
					end
					sample(stride)
					if stride > 1 and moving[pi] then sample(math.floor(stride / 2)) end
					roads[#roads+1] = {pi = pi, points = road}
					longest = math.max(longest, #road)
				end
			end
			for i = 1, longest do
				for _, lane in ipairs(roads) do
					local p = lane.points[i]
					if p then offer(p.x, p.y, lane.pi, p.ni) end
				end
			end
			if #out > 0 then row.move_candidates = out end
		end
		for _, row in ipairs(data.heroes) do
			local h = store.entities[row.id]
			if h and not row.dead and not row.is_clone and row.state ~= "moving"
				and (row.ranged_threat_id or (row.state == "idle" and not row.recent_support
					and row.hp and row.hp_max and row.hp >= 0.85 * row.hp_max
					and row.progression.can_level_in_stage and ((row.idle_sec or 0) >= 8
						or row.no_contact_sec or row.xp_stalled_sec))) then
				candidates(h, row)
			end
		end
	end

	local function nearest_hero_anchor(P, store, anchor, path_index, strict)
		if anchor.pi then return anchor end
		local best, threats = nil, {}
		for _, e in pairs(strict and {} or store.entities) do
			if e.enemy and e.nav_path and e.nav_path.pi and not (e.health and e.health.dead) then
				local pi = e.nav_path.pi
				local n = compute_enemy_progress(P, e.nav_path)
				if n then threats[pi] = math.min(threats[pi] or math.huge, n) end
			end
		end
		for pi, sub in ipairs(P.paths) do
			if (not path_index or pi == path_index) and (not P.is_path_active or P:is_path_active(pi)) then
				local threat = threats[pi] or math.huge
				for i, pt in ipairs(sub[1] or {}) do
					local d = vec_dist(pt.x, pt.y, anchor.x, anchor.y)
					if d <= 64 and (not best or d < best.d - (strict and 0 or 1) or (math.abs(d - best.d) <= 1 and threat < best.threat)) then
						best = { d=d, pi=pi, ni=i, threat=threat }
					elseif strict and best and d == best.d and pi ~= best.pi then
						best.ambiguous = true
					end
				end
			end
		end
		if not (best and best.ambiguous) then return best end
	end

	-- Increasing node indices follow enemies towards the exit. Shorten the
	-- requested step only for manual movement. Retreat must take the full step.
	local function offset_hero_anchor(P, store, h, anchor, offset, path_index, strict)
		local best = nearest_hero_anchor(P, store, anchor, path_index, strict)
		if not best then return nil end
		local nodes, start, dir = P.paths[best.pi][1], best.ni, offset == "front" and -1 or 1
		local i, dist = start, 0
		while nodes[i+dir] and dist < 36 do
			dist = dist + vec_dist(nodes[i].x, nodes[i].y, nodes[i+dir].x, nodes[i+dir].y)
			i = i + dir
		end
		if strict and (dist < 36 or not P.is_node_valid) then return nil end
		for j = i, strict and i or start, -dir do
			local pt = nodes[j]
			if not P.is_node_valid or P:is_node_valid(best.pi, j, rawget(_G, "NF_RALLY")) then
				local ok, _, _, wp = validate_hero_move_dest(h, pt.x, pt.y, strict)
				if ok then return pt, wp, best.pi, j == start end
			end
		end
	end

	local function resolve_near_tower_move_dest(store, h, near_tower_raw, offset, path_index, strict)
		local parsed = tostring(near_tower_raw or "")
		parsed = string.gsub(parsed, "^%s+", "")
		parsed = string.gsub(parsed, "%s+$", "")
		if string.sub(parsed, 1, 1) == "T" or string.sub(parsed, 1, 1) == "t" then
			parsed = string.sub(parsed, 2)
		end
		if #parsed == 0 then
			return nil, nil, "INVALID_PARAMS", "Field 'near_tower' must specify a tower slot like 'T3' or holder_id"
		end

		local tw = find_tower_entity(store, { holder_id = parsed })
		if strict then
			if not tw or tw.tower.holder_id ~= parsed or tw.tower.type == "build_animation"
				or tw.tower.destroy or tw.tower.sell or tw.tower.upgrade_to then
				return nil, nil, "INVALID_TARGET", "Expected an exact, stable tower holder"
			end
			for _,e in pairs(store.entities) do
				if e ~= tw and e.tower and e.tower.holder_id == parsed then
					return nil, nil, "INVALID_TARGET", "Ambiguous tower holder"
				end
			end
		elseif not tw then
			tw = find_tower_entity(store, { tower_id = parsed })
		end
		if not tw then
			return nil, nil, "INVALID_TARGET", "Tower slot not found for near_tower: " .. tostring(near_tower_raw)
		end

		local slot_label = "T" .. tostring((type(tw.tower) == "table" and tw.tower.holder_id) or parsed)
		local candidates = {}

		-- Priority 1: Active built barrack's current rally_pos
		if tw.tower_holder == nil and type(tw.tower) == "table" and tw.tower.type ~= "build_animation"
			and type(tw.barrack) == "table" and type(tw.barrack.rally_pos) == "table" then
			local rx, ry = finite_num(tw.barrack.rally_pos.x), finite_num(tw.barrack.rally_pos.y)
			if rx ~= nil and ry ~= nil then
				table.insert(candidates, { x = rx, y = ry, source = "barrack_rally" })
			end
		end

		-- Priority 2: Tower default_rally_pos (if defined)
		if type(tw.tower) == "table" and type(tw.tower.default_rally_pos) == "table" then
			local dx, dy = finite_num(tw.tower.default_rally_pos.x), finite_num(tw.tower.default_rally_pos.y)
			if dx ~= nil and dy ~= nil then
				table.insert(candidates, { x = dx, y = dy, source = "default_rally" })
			end
		end

		-- Priority 3: Active path nodes covered by this tower/holder, sorted by distance to tower center
		local P = safe_require("path_db")
		if strict and (not P or not P.paths or not P.is_path_active) then
			return nil, nil, "INVALID_TARGET", "Cannot verify active path"
		end
		if (not strict or #candidates == 0) and type(P) == "table" and type(P.paths) == "table" and type(tw.pos) == "table" then
			local tx = finite_num(tw.pos.x) or 0
			local ty = finite_num(tw.pos.y) or 0
			local ro = (type(tw.tower) == "table" and type(tw.tower.range_offset) == "table") and tw.tower.range_offset or nil
			local cx = tx + (ro and finite_num(ro.x) or 0)
			local cy = ty + (ro and finite_num(ro.y) or 0)
			local eff_range = (type(tw.attacks) == "table" and finite_num(tw.attacks.range))
				or (type(tw.barrack) == "table" and finite_num(tw.barrack.rally_range))
				or 160

			local in_cov = {}
			local near_any = {}
			for pi, subpaths in ipairs(P.paths) do
				local active = true
				if type(P.is_path_active) == "function" then
					local ok_a, v = pcall(P.is_path_active, P, pi)
					if strict and not ok_a then return nil, nil, "INVALID_TARGET", "Cannot verify active path" end
					if ok_a then
						active = (v == true)
					end
				end
				if active and (not path_index or path_index == pi) and type(subpaths) == "table" and type(subpaths[1]) == "table" then
					local nodes = subpaths[1]
					local n_cnt = #nodes
					local start_i = (n_cnt > 2) and 2 or 1
					local end_i = (n_cnt > 2) and (n_cnt - 1) or n_cnt
					for ni = start_i, end_i do
						local pt = nodes[ni]
						if type(pt) == "table" then
							local px, py = finite_num(pt.x), finite_num(pt.y)
							if px ~= nil and py ~= nil then
								local dx = px - cx
								local dy_e = (py - cy) / 0.7
								local ed = math.sqrt(dx * dx + dy_e * dy_e)
								local d = vec_dist(px, py, tx, ty)
								if ed <= eff_range then
									table.insert(in_cov, { x=px, y=py, d=d, pi=pi, ni=ni, source="path_anchor" })
								elseif not strict and d <= 260 then
									table.insert(near_any, { x=px, y=py, d=d, pi=pi, ni=ni, source="path_anchor" })
								end
							end
						end
					end
				end
			end
			table.sort(in_cov, function(a, b) return a.d < b.d end)
			if strict and in_cov[2] and in_cov[1].d == in_cov[2].d then
				return nil, nil, "INVALID_TARGET", "Ambiguous path anchor"
			end
			table.sort(near_any, function(a, b) return a.d < b.d end)
			for _, item in ipairs(in_cov) do
				table.insert(candidates, item)
			end
			for _, item in ipairs(near_any) do
				table.insert(candidates, item)
			end
		end

		-- Fallback when path_db has no paths (e.g. minimal mock): tower pos itself
		if not strict and #candidates == 0 and type(tw.pos) == "table" then
			local tx, ty = finite_num(tw.pos.x), finite_num(tw.pos.y)
			if tx ~= nil and ty ~= nil then
				table.insert(candidates, { x = tx, y = ty, source = "tower_pos" })
			end
		end

		local last_code, last_msg = "UNREACHABLE_TARGET", "No legal walkable anchor found near " .. slot_label
		for _, cand in ipairs(candidates) do
			if offset and offset ~= "center" and P and P.paths and next(P.paths) then
				local pt, waypoints, pi, centered = offset_hero_anchor(P, store, h, cand, offset, path_index, strict)
				if pt then
					return pt.x, pt.y, nil, nil, waypoints, slot_label, "path_offset", pi, centered and "center" or offset, tw
				end
			elseif not path_index and (not strict or offset == "center") then
				local ok_v, err_c, err_m, wp = validate_hero_move_dest(h, cand.x, cand.y, strict)
				if ok_v then
					return cand.x, cand.y, nil, nil, wp, slot_label, cand.source, nil, offset and "center", tw
				end
				last_code, last_msg = err_c or last_code, err_m or last_msg
			end
			if strict then break end
		end
		if path_index then
			return nil, nil, "INVALID_TARGET", "No legal nearby anchor on requested active path"
		end
		return nil, nil, last_code, last_msg
	end

	-- The probe and the final paused write use the same pure resolver. No
	-- waypoint installation, rally edits, GUI feedback or simulation ticks here.
	function Retreat.hero(store, id)
		local h = store.entities[id]
		if not h or h.id ~= id or not h.hero or is_hero_clone(h) or not h.health
			or (store.level and store.level.locked_hero) or not h.nav_rally
			or not h.pos or not h.nav_rally.pos
			or not finite_num(h.pos.x) or not finite_num(h.pos.y)
			or not finite_num(h.nav_rally.pos.x) or not finite_num(h.nav_rally.pos.y) then
			return nil, "INVALID_TARGET"
		end
		local sprite = h.render and h.render.sprites and h.render.sprites[1]
		local anim = string.lower(sprite and sprite.name or "")
		if h.health.dead ~= false or (finite_num(h.health.hp) or 0) <= 0 or (finite_num(h.health.hp_max) or 0) <= 0
			or anim:find("^respawn") or anim:find("^raise") or anim:find("^death") or anim:find("^dead") then
			return nil, "HERO_DEAD"
		end
		return h
	end

	function Retreat.low(r)
		local hp = r.hero.health
		return hp.hp / hp.hp_max <= r.spec.hp_lte
	end

	function Retreat.poll(store, retreat, hero_just_died, hit)
		-- Keep the first true crossing tick even inside a click burst or purchase.
		if not Retreat.valid(store, retreat) then
			if not hero_just_died then hit("retreat_invalid", {hero_id=retreat.spec.hero_id}) end
		elseif not retreat.hit and Retreat.low(retreat) then
			local h = retreat.hero
			retreat.hit = {hero_id=h.id, tick=store.tick, hp=h.health.hp, hp_max=h.health.hp_max}
			hit("hero_low_hp", retreat.hit)
		end
	end

	function Retreat.valid(store, r)
		local t, tw = r.spec.target, r.tower
		return Retreat.hero(store, t.hero_id) == r.hero and r.hero.template_name == t.template_name
			and (not t.tower_id or (tw and store.entities[t.tower_id] == tw and tw.tower and tw.pos
				and tw.tower.holder_id == t.holder_id and finite_num(t.tower_x) and finite_num(t.tower_y)
				and math.abs(tw.pos.x - t.tower_x) <= 1e-9 and math.abs(tw.pos.y - t.tower_y) <= 1e-9))
	end

	function Retreat.resolve(store, h, to)
		local t = {hero_id=h.id, template_name=h.template_name}
		if to.near_tower then
			local x,y,code,_,wp,_,source,pi,offset,tw =
				resolve_near_tower_move_dest(store, h, to.near_tower, to.offset, to.path_index, true)
			if not x then return nil, code end
			t.x, t.y, t.tower_id, t.holder_id = x, y, tw.id, tw.tower.holder_id
			t.tower_x, t.tower_y = tw.pos.x, tw.pos.y
			t.anchor_source, t.path_index, t.offset = source, pi, offset
			return t, nil, wp
		end
		if not finite_num(to.x) or not finite_num(to.y) then return nil, "INVALID_PARAMS" end
		local ok, code, _, wp = validate_hero_move_dest(h, to.x, to.y, true)
		if not ok then return nil, code end
		t.x, t.y = to.x, to.y
		return t, nil, wp
	end

	function Retreat.probe(g, data, probe)
		data.guarded_retreat = true
		if type(probe) == "table" then
			if data.gui_hidden or data.pause_menu_open or data.notification_open then return end
			local h, code = Retreat.hero(g.store, probe.hero_id)
			if not h then data.retreat_error = code; return end
			data.retreat_target, data.retreat_error = Retreat.resolve(g.store, h, probe.to)
		else
			local r = M.tracker.retreat
			if not r or r.running then return end
			data.retreat_hit = r.hit
			if r.spec.done and Retreat.hero(g.store, r.spec.hero_id) == r.hero then
				local p = r.hero.nav_rally.pos
				data.retreat_rally = {x=p.x, y=p.y}
			end
		end
	end

	function Retreat.bind(g, guard, params)
		local spec = guard.retreat
		if type(spec) ~= "table" or spec.type ~= "hero_retreat" or spec.max_actions ~= 1 or spec.done ~= false
			or not finite_num(spec.hp_lte) or spec.hp_lte <= 0 or spec.hp_lte >= 1 or not finite_num(spec.hero_id)
			or type(spec.to) ~= "table" or type(spec.target) ~= "table" or spec.hero_id ~= spec.target.hero_id
			or params.hero_low_hp ~= 0 or not params.enabled or not params.hero_ready or not params.hero_died
			or not params.life_lost or not params.leak_danger or not params.tower_destroyed or not params.tower_blocked then
			return nil
		end
		local r = {spec=spec, hero=g.store.entities[spec.hero_id], tower=g.store.entities[spec.target.tower_id],
			queue=guard.purchase_queue, stop={funds=false, borrowed=false, unblock=guard.unblock}}
		if r.hero and Retreat.valid(g.store, r) and not Retreat.low(r) then return r end
	end

	local function same_binding(a, b)
		if type(a) ~= "table" or type(b) ~= "table" then return false end
		for k,v in pairs(a) do
			if type(v) == "table" then
				if not same_binding(v, b[k]) then return false end
			elseif v ~= b[k] and not (finite_num(v) and finite_num(b[k]) and math.abs(v - b[k]) <= 1e-9) then
				return false
			end
		end
		for k in pairs(b) do if a[k] == nil then return false end end
		return true
	end

	function Retreat.matches(store, guard, moving, stepping)
		local r = M.tracker.retreat
		if not r or r.running or r.queue ~= guard.purchase_queue or guard.unblock ~= r.stop.unblock
			or not same_binding(r.spec, guard.retreat) then return false end
		if r.spec.done then return not moving and Retreat.hero(store, r.spec.hero_id) == r.hero end
		if not Retreat.valid(store, r) then return false end
		if moving then return Retreat.low(r) and same_binding(r.hit, guard.retreat_hit) end
		-- Finish only the already-issued bounded burst. The next guarded
		-- command must handle the witnessed crossing before any other write.
		if stepping and r.hit then return true end
		return not r.hit and not Retreat.low(r)
	end

	local function handle_move_hero(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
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

		local wx = finite_num(params.x)
		local wy = finite_num(params.y)
		local wp = nil
		local resolved_near_tower = nil
		local resolved_source = nil
		local resolved_pi, resolved_offset
		local offset, pi = params.offset, params.path_index
		local guard = params.pause_guard
		if offset ~= nil or pi ~= nil then
			if not params.near_tower or params.x ~= nil or params.y ~= nil
				or (offset ~= "front" and offset ~= "center" and offset ~= "back")
				or (pi ~= nil and (not finite_num(pi) or pi < 1 or pi % 1 ~= 0 or offset == "center")) then
				return err_resp("INVALID_PARAMS", "Use near_tower with front, center or back. path_index requires front/back.")
			end
		end

		if guard ~= nil then
			if type(guard) ~= "table" or not guard.retreat or not matches_pause(g, guard, false, true)
				or M.tracker.retreat.hero ~= h or params.hero_id ~= h.id then
				return err_resp("STALE_PAUSE", "Hero or low-health stop changed before retreat")
			end
			local spec = guard.retreat
			if not same_binding(spec.to, {x=wx, y=wy, near_tower=params.near_tower, offset=offset, path_index=pi}) then
				return err_resp("INVALID_TARGET", "Retreat command differs from authorization")
			end
			local t, code, path = Retreat.resolve(g.store, h, spec.to)
			if not t or not same_binding(t, spec.target) then
				return err_resp(code or "INVALID_TARGET", "Retreat point changed or became unreachable")
			end
			wx, wy, wp = t.x, t.y, path
			resolved_near_tower = t.holder_id and ("T" .. t.holder_id)
			resolved_source, resolved_pi, resolved_offset = t.anchor_source, t.path_index, t.offset
			M.tracker.retreat.spec.done = true
		elseif wx ~= nil and wy ~= nil then
			local ok_v, err_c, err_m, v_wp = validate_hero_move_dest(h, wx, wy)
			if not ok_v then
				return err_resp(err_c, err_m)
			end
			wp = v_wp
		elseif params.near_tower ~= nil then
			local rx, ry, err_c, err_m, r_wp, slot_lbl, src, path, actual =
				resolve_near_tower_move_dest(g.store, h, params.near_tower, offset, pi)
			if rx == nil or ry == nil then
				return err_resp(err_c or "UNREACHABLE_TARGET", err_m or "Could not resolve near_tower anchor")
			end
			wx, wy, wp = rx, ry, r_wp
			resolved_near_tower = slot_lbl
			resolved_source = src
			resolved_pi, resolved_offset = path, actual
		else
			return err_resp("INVALID_PARAMS", "Must provide finite numbers 'x' and 'y', or 'near_tower' (e.g. 'T3')")
		end

		if type(h.nav_grid) == "table" and not h.nav_grid.ignore_waypoints and wp ~= nil then
			h.nav_grid.waypoints = wp
		end
		h.nav_rally.new = true
		h.nav_rally.pos = make_vec(wx, wy)
		h.nav_rally.center = make_vec(wx, wy)
		if h.id ~= nil then
			M.tracker.hero_idle_since[h.id] = nil
		end
		if type(g.game_gui) == "table" and type(g.game_gui.show_point_confirm) == "function" then
			pcall(g.game_gui.show_point_confirm, g.game_gui, wx, wy)
		end

		local resp_data = {
			action = "move_hero",
			hero_id = h.id,
			template_name = h.template_name,
			rally_pos = { x = round2(wx), y = round2(wy) },
		}
		if resolved_near_tower ~= nil then
			resp_data.near_tower = resolved_near_tower
			resp_data.anchor_source = resolved_source
			resp_data.path_index, resp_data.offset = resolved_pi, resolved_offset
		end
		return { ok = true, data = resp_data }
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
		local guard = params.pause_guard
		if guard ~= nil then
			-- The manual resolver accepts aliases and prioritizes slot. No such
			-- ambiguity is allowed for an automatic cast.
			if type(guard) ~= "table" or not guard.reinforcements or params.ability_id ~= "power_2"
				or params.slot ~= 2 or type(params.x) ~= "number" or type(params.y) ~= "number" then
				return err_resp("INVALID_PARAMS", "Only an explicit power_2 cast can be guarded")
			end
			if not matches_pause(g, guard, false, false, true) then
				return err_resp("STALE_PAUSE", "Reinforcement stop changed before cast")
			end
		elseif M.tracker.reinforcements then
			return err_resp("STALE_PAUSE", "Missing reinforcement guard")
		end
		local spec = resolve_ability_spec(params)
		if not spec or (guard and (spec.slot ~= 2 or spec.id ~= "power_2" or spec.key ~= "power_2")) then
			return err_resp("INVALID_ABILITY", format_supported_abilities())
		end

		local info, btn, controller, lookup_error = inspect_ability(g, spec)
		if not info or not btn then
			return err_resp("ABILITY_UNAVAILABLE", "Ability button not found: " .. spec.id)
		end
		if not info.usable then
			local reason = info.unusable_reason == "INTERNAL_ERROR" and lookup_error or info.unusable_reason
			return err_resp(info.unusable_reason or "ABILITY_UNAVAILABLE", "Ability cannot be cast: " .. tostring(reason), {
				ability = info,
			})
		end
		if type(btn.fire) ~= "function" then
			return err_resp("ABILITY_UNAVAILABLE", "Ability button lacks fire() method")
		end

		local wx = finite_num(params.x)
		local wy = finite_num(params.y)
		if wx == nil or wy == nil then
			return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' must be finite numbers for targeted ability " .. spec.id)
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
				-- Native GUI short-circuit order. KR3 L17 commits got_thunder here.
				local ok_fn, res = pcall(store.level.fn_can_power, store.level, store, gui_p1, make_vec(wx, wy))
				if not ok_fn then
					return err_resp("INTERNAL_ERROR", "fn_can_power error: " .. tostring(res))
				end
				valid = res
			end
			if not valid and type(GR) == "table" and type(GR.cell_is) == "function" and t_water then
				valid = GR:cell_is(wx, wy, t_water) == true
			end
			if not valid then
				return err_resp("INVALID_TERRAIN", "power_1 target is not near a valid path or water tile")
			end
		elseif spec.slot == 2 and not guard then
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
			local ok_cf, allowed = pcall(controller.can_fire_fn, controller, wx, wy, store)
			if not ok_cf then
				return err_resp("INTERNAL_ERROR", "can_fire_fn error: " .. tostring(allowed))
			end
			if not allowed then
				local code, message = config.ultimate_rejection(info.controller_name, controller.can_fire_fn, wx, wy, P, GR)
				return err_resp(code, message, {
					reason = string.lower(code), controller_name = info.controller_name,
					ability_id = spec.id, x = wx, y = wy,
				})
			end
		end

		if guard then
			local code = Reinforce.cast(g, M.tracker.reinforcements, info, btn, wx, wy)
			if code then return err_resp(code, "Cannot verify reinforcement cast") end
		else
			btn:fire(wx, wy)
		end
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

	local function handle_click_entity(params)
		params = type(params) == "table" and params or {}
		local ok_w, code_w, msg_w, g = M.assert_write_allowed()
		if not ok_w then
			return err_resp(code_w, msg_w)
		end

		local clicks = 1
		if params.clicks ~= nil then
			local c = finite_num(params.clicks)
			if not c or c < 1 or c > 10 or math.floor(c) ~= c then
				return err_resp("INVALID_PARAMS", "Field 'clicks' must be an integer between 1 and 10")
			end
			clicks = c
		end

		local store = g.store
		if type(store.entities) ~= "table" then
			return err_resp("INVALID_TARGET", "No entities table available")
		end

		local e = nil
		if params.entity_id ~= nil then
			e = store.entities[params.entity_id]
			if e == nil then
				local nid = tonumber(params.entity_id)
				if nid ~= nil then
					e = store.entities[nid]
				end
			end
			if type(e) ~= "table" then
				return err_resp("INVALID_TARGET", "Entity not found: " .. tostring(params.entity_id))
			end
		elseif params.holder_id ~= nil or params.tower_id ~= nil then
			-- Shortcut: resolve a blocked built tower directly to the blocking modifier polling e.ui.clicked
			local tower = find_tower_entity(store, params)
			if not tower then
				return err_resp("INVALID_TARGET", "Tower not found for unblock shortcut")
			end
			if tower.tower.blocked ~= true then
				return err_resp("TOWER_NOT_BLOCKED", "Target tower is not currently blocked")
			end
			-- 1. Prefer active click_proxies registered by SU.ui_click_proxy_add
			if type(tower.ui) == "table" and type(tower.ui.click_proxies) == "table" then
				for _, p in pairs(tower.ui.click_proxies) do
					if type(p) == "table" and p.id ~= nil and store.entities[p.id] ~= nil then
						if classify_interactable(store.entities[p.id], store) ~= nil then
							e = store.entities[p.id]
							break
						end
					end
				end
			end
			-- 2. Fallback scan of modifiers targeting this tower
			if e == nil then
				local blockers = collect_tower_blockers(store)[tower.id] or {}
				for _, m in ipairs(blockers) do
					if classify_interactable(m, store) ~= nil then
						e = m
						break
					end
				end
			end
			if e == nil then
				return err_resp("NOT_CLICKABLE", "Tower blocker is timed-only and cannot be clicked to unblock")
			end
		else
			return err_resp("INVALID_PARAMS", "Must provide 'entity_id', 'holder_id', or 'tower_id'")
		end

		local info = classify_interactable(e, store)
		if info == nil then
			if e.tower ~= nil or e.tower_holder ~= nil or e.hero ~= nil or e.soldier ~= nil
				or e.delayed_play ~= nil or e.click_play ~= nil then
				return err_resp("NOT_INTERACTABLE", "Entity is not a legal tactical interactable: " .. tostring(e.template_name or e.id))
			end
			if type(e.ui) ~= "table" or e.ui.can_click ~= true then
				return err_resp("NOT_CLICKABLE", "Entity ui.can_click is not true: " .. tostring(e.template_name or e.id))
			end
			return err_resp("NOT_INTERACTABLE", "Entity is not in the tactical interactable allowlist: " .. tostring(e.template_name or e.id))
		end
		if info.ready ~= true then
			return err_resp("INTERACTABLE_NOT_READY", "Interactable entity is not ready (recharging or pre-wave)", {
				interactable = info,
			})
		end

		local target_id = e.id
		local target_tower_id = info.target_tower_id
		local target_holder_id = info.target_holder_id
		local guard = params.pause_guard
		if guard ~= nil and (not matches_pause(g, guard) or info.kind ~= "tower_unblock"
			or guard.unblock ~= true or guard.holder_id ~= target_holder_id
			or guard.tower_id ~= target_tower_id) then
			return err_resp("STALE_PAUSE", "Tower or stop changed before click")
		end
		local clicks_applied = 0
		local total_pulse_ticks = 0
		local early_stopped = false

		-- Shield auto_pause during 1-tick micro-steps so clicks never misfire auto-pause mid-burst
		M._microstep_depth = M._microstep_depth + 1
		local ok_loop, loop_err = pcall(function()
			for _ = 1, clicks do
				if guard and not matches_pause(g, guard, true) then
					early_stopped = true
					break
				end
				local cur = store.entities[target_id]
				if type(cur) ~= "table" then
					early_stopped = true
					break
				end
				local cur_info = classify_interactable(cur, store)
				if cur_info == nil or cur_info.ready ~= true then
					early_stopped = true
					break
				end
				-- Native front-door click (verified game_gui.lua P#279 L5085)
				cur.ui.clicked = true
				clicks_applied = clicks_applied + 1

				local pt1 = pulse_sim_ticks(g, 1, nil)
				total_pulse_ticks = total_pulse_ticks + pt1

				-- Settle tick for tower_unblock coroutines (e.g. KR1 mod_jt_tower yields after clearing
				-- clicked and checks `while clicks < required_clicks` on the following tick)
				local after1 = store.entities[target_id]
				if (not guard or matches_pause(g, guard, true))
					and type(after1) == "table" and type(after1.ui) == "table" and after1.ui.clicked == nil then
					local after_info = classify_interactable(after1, store)
					if after_info ~= nil and after_info.kind == "tower_unblock" then
						local pt2 = pulse_sim_ticks(g, 1, nil)
						total_pulse_ticks = total_pulse_ticks + pt2
					end
				end
			end
		end)
		M._microstep_depth = math.max(0, M._microstep_depth - 1)
		if not ok_loop then
			return err_resp("INTERNAL_ERROR", "click_entity simulation step failed: " .. tostring(loop_err))
		end

		local final_e = store.entities[target_id]
		local final_info = (type(final_e) == "table") and classify_interactable(final_e, store) or nil
		local still_clickable = (final_info ~= nil and final_info.ready == true)
		local target_tower_blocked = nil
		local target_tower_releasing = nil
		if target_tower_id ~= nil then
			local tt = store.entities[target_tower_id]
			target_tower_blocked = (type(tt) == "table" and type(tt.tower) == "table" and tt.tower.blocked == true) or false
			if not target_tower_blocked then
				M.tracker.blocked_towers[tostring(target_holder_id or target_tower_id)] = nil
			elseif get_game_id() == "kr1" and final_e == e and clicks_applied > 0 and not still_clickable then
				local phase = (e.template_name == "mod_veznan_tower" and "remove")
					or (e.template_name == "mod_jt_tower" and "end")
				if is_modifier_releasing(e, tt, phase) then
					click_releases[e] = phase
					target_tower_releasing = true
				end
			end
		end

		local resp_data = {
			action = "click_entity",
			entity_id = target_id,
			template_name = info.template_name,
			kind = info.kind,
			clicks_requested = clicks,
			clicks_applied = clicks_applied,
			early_stopped = early_stopped,
			still_clickable = still_clickable,
			pulse_ticks = total_pulse_ticks,
			gold = finite_num(store.player_gold) or 0,
			tick = finite_num(store.tick) or 0,
		}
		if target_tower_id ~= nil then
			resp_data.target_tower_id = target_tower_id
			resp_data.target_holder_id = target_holder_id
			resp_data.target_tower_blocked = target_tower_blocked
			resp_data.target_tower_releasing = target_tower_releasing
		end
		return { ok = true, data = resp_data }
	end

	local function handle_buy_tower_soldier(params)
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Tower is currently blocked; unblock it first")
		end

		local menu_items = get_tower_menu_items(e)
		local options = {}
		if type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "tw_buy_soldier" and type(item.action_arg) == "string" then
					table.insert(options, item.action_arg)
				end
			end
		end
		if #options == 0 then
			return err_resp("NO_SOLDIER_AVAILABLE", "Tower does not support tw_buy_soldier")
		end

		local chosen = nil
		if params.soldier ~= nil then
			if type(params.soldier) ~= "string" or #params.soldier == 0 then
				return err_resp("INVALID_PARAMS", "Field 'soldier' must be a non-empty string when provided")
			end
			for _, sname in ipairs(options) do
				if sname == params.soldier then
					chosen = sname
					break
				end
			end
			if not chosen then
				return err_resp("INVALID_SOLDIER", "Soldier not purchasable at this tower: " .. tostring(params.soldier), {
					options = options,
				})
			end
		elseif #options == 1 then
			chosen = options[1]
		else
			return err_resp("AMBIGUOUS_SOLDIER", "Multiple soldier types available; specify 'soldier'", {
				options = options,
			})
		end

		local b = type(e.barrack) == "table" and e.barrack or nil
		if not b then
			return err_resp("ACTION_UNAVAILABLE", "Tower lacks barrack component for tw_buy_soldier")
		end
		if b.unit_bought ~= nil then
			return err_resp("TOWER_BUSY", "A soldier purchase is already pending on this tower")
		end
		local cur_s = count_barrack_soldiers(b)
		local max_s = finite_num(b.max_soldiers) or 0
		if max_s > 0 and cur_s >= max_s then
			return err_resp("BARRACK_FULL", string.format("Barrack is full (%d/%d soldiers)", cur_s, max_s), {
				soldiers_current = cur_s,
				soldiers_max = max_s,
			})
		end

		local entity_db = safe_require("entity_db")
		local price = nil
		if entity_db and type(entity_db.get_template) == "function" then
			local ok_t, stpl = pcall(entity_db.get_template, entity_db, chosen)
			if ok_t and type(stpl) == "table" and type(stpl.unit) == "table" then
				price = finite_num(stpl.unit.price)
			end
		end
		if price == nil then
			return err_resp("PRICE_UNKNOWN", "Could not resolve gold price for soldier: " .. tostring(chosen))
		end
		local gold_before = finite_num(store.player_gold) or 0
		if gold_before < price then
			return err_resp("INSUFFICIENT_GOLD", string.format("Need %d gold, have %d", price, gold_before), {
				required = price,
				gold = gold_before,
			})
		end

		-- Native front-door write (verified game_gui.lua P#289 + all/scripts.lua P#57)
		b.unit_bought = chosen
		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return b.unit_bought == nil
		end)
		local gold_after = finite_num(store.player_gold) or 0

		return {
			ok = true,
			data = {
				action = "buy_tower_soldier",
				soldier = chosen,
				settled = settled,
				settlement = settled and "settled" or "pending",
				expected_cost = price,
				pending_reason = not settled and "Awaiting native soldier registration and charge; observe before ordering again" or nil,
				pulse_ticks = pulse_ticks,
				cost = gold_before - gold_after,
				gold = gold_after,
				tick = finite_num(store.tick) or 0,
				tower = serialize_tower(e, store),
			},
		}
	end

	local function handle_buy_tower_attack(params)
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Tower is currently blocked; unblock it first")
		end

		local menu_items = get_tower_menu_items(e)
		local options = {}
		if type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "tw_buy_attack" then
					local idx = tonumber(item.action_arg)
					if idx ~= nil then
						table.insert(options, idx)
					end
				end
			end
		end
		if #options == 0 then
			return err_resp("ACTION_UNAVAILABLE", "Tower does not support tw_buy_attack")
		end

		local chosen_idx = nil
		if params.attack_index ~= nil then
			local req_idx = finite_num(params.attack_index)
			if req_idx == nil then
				return err_resp("INVALID_PARAMS", "Field 'attack_index' must be a number")
			end
			for _, opt_i in ipairs(options) do
				if opt_i == req_idx then
					chosen_idx = opt_i
					break
				end
			end
			if chosen_idx == nil then
				return err_resp("INVALID_ATTACK", "Attack index not available on this tower: " .. tostring(params.attack_index), {
					options = options,
				})
			end
		elseif #options == 1 then
			chosen_idx = options[1]
		else
			return err_resp("AMBIGUOUS_ATTACK", "Multiple purchasable attacks available; specify 'attack_index'", {
				options = options,
			})
		end

		local us = type(e.user_selection) == "table" and e.user_selection or nil
		if not us then
			return err_resp("ACTION_UNAVAILABLE", "Tower lacks user_selection component")
		end
		if type(e.ui) == "table" and e.ui.can_select == false then
			return err_resp("TOWER_BUSY", "Tower special unit is currently busy/in-flight (ui.can_select == false)")
		end
		if attack_pending(us) then
			return err_resp("TOWER_BUSY", "Tower already has a pending attack order")
		end

		local atk = (type(e.attacks) == "table" and type(e.attacks.list) == "table") and e.attacks.list[chosen_idx] or nil
		if type(atk) ~= "table" then
			return err_resp("ACTION_UNAVAILABLE", "Attack entry not found in tower.attacks.list[" .. tostring(chosen_idx) .. "]")
		end
		local now_ts = finite_num(store.tick_ts) or 0
		local cd_total = finite_num(atk.cooldown)
		local atk_ts = finite_num(atk.ts)
		if cd_total ~= nil and cd_total > 0 and atk_ts ~= nil then
			local cd_rem = math.max(0, cd_total - (now_ts - atk_ts))
			if cd_rem > 0.05 then
				return err_resp("ON_COOLDOWN", string.format("Attack #%d is on cooldown (%.2fs remaining)", chosen_idx, cd_rem), {
					cooldown_remaining = round2(cd_rem),
				})
			end
		end

		local price = finite_num(atk.price)
		if price == nil then
			return err_resp("PRICE_UNKNOWN", "Could not resolve gold price for attack #" .. tostring(chosen_idx))
		end
		local gold_before = finite_num(store.player_gold) or 0
		if gold_before < price then
			return err_resp("INSUFFICIENT_GOLD", string.format("Need %d gold, have %d", price, gold_before), {
				required = price,
				gold = gold_before,
			})
		end

		local needs_point = not (us.ignore_point == true)
		local wx, wy = nil, nil
		if needs_point then
			wx = finite_num(params.x)
			wy = finite_num(params.y)
			if wx == nil or wy == nil then
				return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' are required for targeted tw_buy_attack")
			end
			if type(us.can_select_point_fn) == "function" then
				local ok_cf, allowed = pcall(us.can_select_point_fn, e, wx, wy, store)
				if not ok_cf then
					return err_resp("INTERNAL_ERROR", "can_select_point_fn error: " .. tostring(allowed))
				end
				if not allowed then
					return err_resp("INVALID_TARGET_POS", "Target coordinates rejected by tower can_select_point_fn")
				end
			end
			-- Native front-door write (verified game_gui.lua P#294 & P#279)
			us.arg = chosen_idx
			us.in_progress = false
			us.new_pos = make_vec(wx, wy)
		else
			-- Native front-door write for ignore_point == true (verified KR3 baby_black_dragon)
			us.arg = chosen_idx
		end

		local pulse_ticks = pulse_sim_ticks(g, 2, function()
			-- KR3 updates can_select on the iteration AFTER clearing arg and
			-- charging gold. Let that gate close before accepting another order.
			return not attack_pending(us) and (needs_point or (e.ui and e.ui.can_select == false))
		end)
		local settled = not attack_pending(us)
		local gold_after = finite_num(store.player_gold) or 0

		local resp_data = {
			action = "buy_tower_attack",
			attack_index = chosen_idx,
			needs_point = needs_point,
			settled = settled,
			settlement = settled and "settled" or "pending",
			expected_cost = price,
			pending_reason = not settled and "Awaiting native attack and charge; observe before ordering again" or nil,
			pulse_ticks = pulse_ticks,
			cost = gold_before - gold_after,
			gold = gold_after,
			tick = finite_num(store.tick) or 0,
			tower = serialize_tower(e, store),
		}
		if needs_point then
			resp_data.target = { x = round2(wx), y = round2(wy) }
		end
		return { ok = true, data = resp_data }
	end

	local function handle_point_tower(params)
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
		if e.tower.blocked == true then
			return err_resp("TOWER_BLOCKED", "Tower is currently blocked; unblock it first")
		end

		local menu_items = get_tower_menu_items(e)
		local has_point = false
		if type(menu_items) == "table" then
			for _, item in ipairs(menu_items) do
				if type(item) == "table" and item.action == "tw_point" then
					has_point = true
					break
				end
			end
		end
		if not has_point then
			return err_resp("ACTION_UNAVAILABLE", "Tower does not support tw_point")
		end

		local us = type(e.user_selection) == "table" and e.user_selection or nil
		if not us then
			return err_resp("ACTION_UNAVAILABLE", "Tower lacks user_selection component")
		end
		local reason = point_status(e, store.tick_ts)
		if reason == "POWER_LOCKED" then
			return err_resp(reason, "Tower ray power must be unlocked (level >= 1) before firing")
		elseif reason == "ACTION_UNAVAILABLE" then
			return err_resp(reason, "Tower lacks its native enemy selection callback")
		elseif reason == "TOWER_BUSY" then
			return err_resp(reason, "Tower already has a pending aim point")
		elseif reason then
			return err_resp(reason, "Tower point attack is not charged yet")
		end

		local needs_point = not (us.ignore_point == true)
		local wx, wy = nil, nil
		if needs_point then
			wx = finite_num(params.x)
			wy = finite_num(params.y)
			if wx == nil or wy == nil then
				return err_resp("INVALID_PARAMS", "Fields 'x' and 'y' must be finite numbers for point_tower")
			end
			if type(us.can_select_point_fn) == "function" then
				local ok_cf, allowed = pcall(us.can_select_point_fn, e, wx, wy, store)
				if not ok_cf then
					return err_resp("INTERNAL_ERROR", "can_select_point_fn error: " .. tostring(allowed))
				end
				if not allowed then
					return err_resp("INVALID_TARGET_POS", "Target coordinates rejected by tower can_select_point_fn")
				end
			end
			-- Native front-door write (verified game_gui.lua P#301 & P#279)
			us.in_progress = false
			us.new_pos = make_vec(wx, wy)
		else
			us.in_progress = false
		end

		-- A settled order means the native tower consumed this point. The
		-- projectile and damage can still be pending during its shoot animation.
		local pulse_ticks, settled = pulse_sim_ticks(g, 2, function()
			return us.new_pos == nil and point_status(e, store.tick_ts) == "ON_COOLDOWN"
		end)

		local resp_data = {
			action = "point_tower",
			needs_point = needs_point,
			settled = settled,
			pulse_ticks = pulse_ticks,
			tick = finite_num(store.tick) or 0,
			tower = serialize_tower(e, store),
		}
		if needs_point then
			resp_data.target = { x = round2(wx), y = round2(wy) }
		end
		return { ok = true, data = resp_data }
	end

	local function handle_restart_level()
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_outcome = true, allow_pause_menu = true, allow_gui_hidden = true })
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

		-- Verified in all-desktop/game_gui.lua P#227-232: clearing nv.show_next matches native skip button
		-- and prevents multi-page notifications (TUTORIAL_1 -> TUTORIAL_2 -> ...) from re-opening page 2.
		local cleared_show_next = (nv.show_next ~= nil)
		nv.show_next = nil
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
				cleared_show_next = cleared_show_next,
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
		click_entity = handle_click_entity,
		buy_tower_soldier = handle_buy_tower_soldier,
		buy_tower_attack = handle_buy_tower_attack,
		point_tower = handle_point_tower,
		send_next_wave = handle_send_next_wave,
		dismiss_notification = handle_dismiss_notification,
		restart_level = handle_restart_level,
	}

	-- Serialize the entire guarded call, not just the segments that happen
	-- to have a private watch. Checking here precedes every native handler,
	-- including configuration and event ACKs which have no write receipt.
	function Orders.authorize(cmd, params, client, write, guard)
		local scope = Orders.scope
		if guard then
			local t = M.tracker
			local initial = guard.initial == true
			if not scope or not scope.guarded or scope.failed or scope.owner ~= client
				or not Orders.same_battle(scope, get_live_game())
				or scope.phase ~= (initial and "configured" or "stopped")
				or (initial and cmd ~= "set_paused")
				or scope.unblock ~= guard.unblock or scope.queue ~= guard.purchase_queue
				or (t.retreat ~= nil) ~= (guard.retreat ~= nil)
				or (t.reinforcements ~= nil) ~= (guard.reinforcements ~= nil)
				or (t.retreat and t.retreat.owner ~= client) or (t.reinforcements and t.reinforcements.owner ~= client)
				or t.watch_failure then
				return err_resp("STALE_PAUSE", "Standing order scope expired or changed", {write_rejected=true})
			end
		elseif scope and scope.guarded then
			local ack = cmd == "get_events" and type(params) == "table" and params.ack_seq ~= nil
			if scope.owner ~= client and (write or cmd == "configure_auto_pause" or ack) then
				return err_resp("ORDER_BUSY", "Another connection owns the active orders", {write_rejected=true})
			end
			-- The TCP owner may still request a protective pause at its watchdog.
			-- Direct calls also exercise manual validation on the stopped frame.
			if client and write and not (cmd == "set_paused" and type(params) == "table" and params.paused == true) then
				return err_resp("STALE_PAUSE", "Missing standing order guard", {write_rejected=true})
			end
		end
	end

	function Orders.handoff(client, params, page)
		local scope = Orders.scope
		if not Orders.owned_by(client) or (scope.phase ~= "stopped" and scope.phase ~= "draining") then return end
		-- The session reads events only on handoff. Retire the watches at
		-- the first page but keep other clients out until the final ACK.
		Orders.clear_watches()
		scope.phase = "draining"
		local ack = type(params) == "table" and finite_num(params.ack_seq)
		local since = type(params) == "table" and finite_num(params.since_seq) or 0
		-- A signal between the last page and its ACK belongs to a later
		-- read. Do not require the owner to acknowledge unseen events.
		if not ack then scope.last_read = page.last_seq end
		if (ack and ack >= (scope.last_read or page.last_seq))
			or (not ack and #page.events == 0 and since >= page.last_seq) then
			Orders.scope = nil
		end
	end

	function M.dispatch_request(req, client)
		if type(req) ~= "table" or type(req.cmd) ~= "string" then
			Orders.clear_owned(client)
			return {
				ok = false,
				id = (type(req) == "table" and req.id) or nil,
				error = { code = "INVALID_REQUEST", message = "Request must be an object with string field 'cmd'" },
			}
		end
		local handler = COMMANDS[req.cmd]
		if not handler then
			Orders.clear_owned(client)
			return {
				ok = false,
				id = req.id,
				error = { code = "UNKNOWN_COMMAND", message = "Unsupported command: " .. tostring(req.cmd) },
			}
		end
		local write = req.cmd ~= "ping" and req.cmd ~= "get_state" and req.cmd ~= "get_events"
			and req.cmd ~= "configure_auto_pause"
		local guard = write and type(req.params) == "table" and req.params.pause_guard
		local protected = type(guard) == "table"
		local denied = Orders.authorize(req.cmd, req.params, client, write, protected and guard)
		if denied then
			Orders.clear_owned(client)
			denied.id = req.id
			return denied
		end
		local g = write and get_live_game()
		local store = g and g.store
		local gold_before = store and finite_num(store.player_gold)
		local w = M.tracker.reinforcements
		Orders.stepping = protected and guard
		local ok, resp = pcall(handler, req.params, client)
		Orders.stepping = false
		local payment = purchase
		purchase = nil
		if not ok then
			resp = err_resp("INTERNAL_ERROR", tostring(resp))
		elseif protected and not resp.ok and not payment
			and resp.error.code ~= "INTERNAL_ERROR" and resp.error.code ~= "UNSETTLED" then
			-- Only explicit validation failures from a returning handler precede
			-- mutation. Never certify an exception or a failed post-write poll.
			resp.error.detail = resp.error.detail or {}
			resp.error.detail.write_rejected = true
		end
		if resp.ok and store and protected and req.cmd ~= "set_paused" then
			local checked, failure = pcall(poll_events_and_auto_pause, g, true)
			if not checked then resp = err_resp("INTERNAL_ERROR", tostring(failure)) end
		end
		if store then
			-- Timestamp each command on the simulation thread, including failed
			-- orders and paused microsteps. No extra get_state round trips.
			local receipt = {
				tick = finite_num(store.tick), tick_ts = finite_num(store.tick_ts),
				event_seq = M.event_log.next_seq - 1,
				wave = finite_num(store.wave_group_number),
				gold_before = gold_before, gold_after = finite_num(store.player_gold),
			}
			if protected and (req.cmd ~= "set_paused" or not resp.ok) then
				-- A veto can interrupt a click burst before a new board read.
				receipt.other_pause_reasons = M.tracker.other_pause_reasons
				receipt.retreat_hit = M.tracker.retreat and M.tracker.retreat.hit
				if w then
					receipt.reinforcement_hit = w.hit
					if req.cmd == "cast_ability" then receipt.cast = w.cast end
				end
				if req.cmd == "move_hero" and resp.ok then
					local h = store.entities[resp.data.hero_id]
					receipt.hero_id = h.id
					receipt.rally_pos = {x=h.nav_rally.pos.x, y=h.nav_rally.pos.y}
				end
			end
			if resp.ok then
				if payment then
					local data = resp.data
					if payment.income > 0 then
						receipt.gold_income = payment.income
						-- Tower handlers measure net spend. Power already reports
						-- the direct debit made before its script tick.
						if req.cmd ~= "buy_tower_power" then data.cost = data.cost + payment.income end
					end
					if payment.invalid or not payment.target or not data.tower
						or store.entities[data.tower.id] ~= payment.target
						or receipt.gold_after ~= payment.balance or data.cost ~= payment.price then
						data.settled = false
					end
				end
				if receipt.gold_after and receipt.gold_after < M.auto_pause.gold_threshold then
					M.tracker.gold_threshold_armed = true
				end
				resp.data.receipt = receipt
			else
				resp.error.detail = resp.error.detail or {}
				resp.error.detail.receipt = receipt
			end
		end
		if resp.ok and req.cmd == "get_events" then
			Orders.handoff(client, req.params, resp.data)
		elseif not resp.ok and Orders.owned_by(client) then
			if M.tracker.watch_failure then
				resp.error.detail = resp.error.detail or {}
				resp.error.detail.standing_order_error = M.tracker.watch_failure.detail
			end
			-- A direct, socket-free unblock validator can check several
			-- rejected inputs on the same stop. Real connections fail closed.
			if client or not (protected and guard.unblock and not guard.purchase_queue
				and not guard.retreat and not guard.reinforcements and resp.error.detail and resp.error.detail.write_rejected) then
				Orders.clear_owned(client)
			end
		end
		resp.id = req.id
		return resp
	end

	function M.process_line(line, client)
		if #line > MAX_LINE_BYTES then
			Orders.clear_owned(client)
			return json.encode({
				ok = false,
				error = { code = "LINE_TOO_LONG", message = "Request exceeds max NDJSON line length" },
			}) .. "\n"
		end
		local ok_dec, req = pcall(json.decode, line)
		if not ok_dec then
			Orders.clear_owned(client)
			return json.encode({
				ok = false,
				error = { code = "MALFORMED_JSON", message = tostring(req) },
			}) .. "\n"
		end
		local resp = M.dispatch_request(req, client)
		local ok_enc, encoded = pcall(json.encode, resp)
		if not ok_enc then
			Orders.clear_owned(client)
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
		if c then Orders.disconnect(c) end
		if c and c.sock then
			local ok, err = pcall(c.sock.close, c.sock)
			if not ok then log_msg("error", "client close error: %s", tostring(err)) end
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
							c.out_buf = c.out_buf .. M.process_line(line, c)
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
		local ok_w, code_w, msg_w, g = M.assert_write_allowed({ allow_outcome = true, allow_pause_menu = true, allow_gui_hidden = true })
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
