-- Private per-execute power_2 watch. Only the paused bridge handler may call fire.
local R = {}
local bit = require("bit")

local function finite(x)
	return type(x) == "number" and x == x and math.abs(x) < math.huge
end

local function positive_int(x)
	return finite(x) and x > 0 and x % 1 == 0
end

local function valid(s)
	return type(s) == "table" and s.type == "reinforcements" and s.ability_id == "power_2" and s.slot == 2
		and (s.condition == "blocked_ground" or s.condition == "ground_intercept")
		and positive_int(s.path_index) and positive_int(s.node_min) and positive_int(s.node_max)
		and s.node_min <= s.node_max and positive_int(s.min_enemies)
		and finite(s.x) and finite(s.y) and finite(s.radius) and s.radius > 0
		and positive_int(s.max_actions) and s.max_actions <= 8
end

local function route(s)
	local P = require("path_db")
	if not (P.paths and P.paths[s.path_index] and P.is_path_active and P:is_path_active(s.path_index) == true
		and P.get_end_node) then return false end
	local last = P:get_end_node(s.path_index)
	return positive_int(last) and s.node_max <= last
end

function R.terrain(s)
	local P, G = require("path_db"), require("grid_db")
	return positive_int(NF_RALLY) and positive_int(TERRAIN_LAND) and positive_int(TERRAIN_ICE)
		and type(P.valid_node_nearby) == "function" and type(G.cell_is_only) == "function"
		and P:valid_node_nearby(s.x, s.y, nil, NF_RALLY) == true
		and G:cell_is_only(s.x, s.y, bit.bor(TERRAIN_LAND, TERRAIN_ICE)) == true
end

local function alive(e)
	return e and e.health and e.health.dead == false and finite(e.health.hp) and e.health.hp > 0
		and not (e.count_group and e.count_group.in_limbo)
end

local function qualifies(store, e, s)
	local n = e.nav_path
	if not n or n.pi ~= s.path_index or not positive_int(n.ni) or n.ni < s.node_min or n.ni > s.node_max
		or not alive(e) or not e.vis or not finite(e.vis.flags) or not finite(e.vis.bans)
		or bit.band(e.vis.flags, F_FLYING) ~= 0 or bit.band(e.vis.bans, F_BLOCK) ~= 0
		or not e.pos or not finite(e.pos.x) or not finite(e.pos.y)
		or (e.pos.x-s.x)^2 + (e.pos.y-s.y)^2 > s.radius^2 then return false end
	local blockers = e.enemy.blockers
	if type(blockers) ~= "table" then return false end
	if s.condition == "ground_intercept" then
		return next(blockers) == nil and not (e.unit and e.unit.is_stunned)
			and e.motion and finite(e.motion.max_speed) and e.motion.max_speed > 0
	end
	for _, id in ipairs(blockers) do
		local friend = store.entities[id]
		if positive_int(id) and alive(friend) and friend.id == id and friend.soldier and friend.vis and finite(friend.vis.flags)
			and bit.band(friend.vis.flags, F_FRIEND) ~= 0 then return true, id end
	end
	return false
end

-- No alarm state, ETA calculations or edge consumption. ID just makes the
-- witness deterministic. The caller supplied the only allowed cast point.
local function sample(store, s)
	local count, witness, blocker = 0
	for id,e in pairs(store.entities) do
		if e.enemy and e.id == id and positive_int(id) then
			local ok, bid = qualifies(store, e, s)
			if ok then
				count = count + 1
				if not witness or id < witness.id then witness, blocker = e, bid end
			end
		end
	end
	if count >= s.min_enemies then
		return {tick=store.tick, condition=s.condition, count=count, path_index=s.path_index,
			enemy_id=witness.id, node_index=witness.nav_path.ni, blocker_id=blocker}
	end
end

-- Only inspect the real reinforcements button. Do not call a level hook.
local function button(g)
	local gui = g.game_gui
	local b = gui and gui.power_2
	if type(b) ~= "table" or b == gui.power_1 or b == gui.power_3 or type(b.fire) ~= "function"
		or type(Power2Button) ~= "table" or b.fire ~= Power2Button.fire
		or type(b.is_disabled) ~= "function" or type(b.cooldown_view) ~= "table"
		or not finite(b.cooldown_time) or b.cooldown_time <= 0 or not finite(g.store.ts) then return nil end
	return b
end

local function ready(b)
	return (b.mode == "ready" or b.mode == "unlocked" or b.mode == "default"
		or b.mode == "highlighted" or b.mode == "selected") and b:is_disabled() == false
end

local function available(b)
	return ready(b) or (b.mode == "cooldown" and finite(b.cooldown_view.start_ts) and b:is_disabled() == true)
end

local function current(g, w)
	local b = button(g)
	return b and b == w.button and b.fire == w.fire and b.cooldown_time == w.total and available(b)
end

local function preflight(g, s)
	if not valid(s) then return "INVALID_PARAMS" end
	if not route(s) then return "INVALID_TARGET" end
	if not R.terrain(s) then return "INVALID_TERRAIN" end
	local b = button(g)
	if not b or not available(b) then return "ABILITY_UNAVAILABLE" end
end

function R.probe(g, data, probe, w)
	data.guarded_reinforcements = true
	local b = button(g)
	local status = {game_ts=g.store.ts}
	if type(probe) == "table" then
		data.reinforcement_error = preflight(g, probe)
		if data.reinforcement_error then return end
		status.spec, status.used = probe, 0
		status.matched = ready(b) and sample(g.store, probe) ~= nil
	elseif w and not w.running and current(g,w) then
		status.used, status.hit = w.spec.used, w.hit
	else
		return
	end
	status.cooldown_time, status.start_ts = b.cooldown_time, b.cooldown_view.start_ts
	data.reinforcement = status
end

function R.bind(g, guard, params)
	local s, b = guard.reinforcements, button(g)
	if preflight(g, s) or s.used ~= 0 or params.enabled ~= true or params.hero_ready ~= true or params.hero_died ~= true
		or params.leak_danger ~= true or params.life_lost ~= true or params.tower_blocked ~= true or params.tower_destroyed ~= true
		or (ready(b) and sample(g.store, s)) then return nil end
	return {spec=s, button=b, fire=b.fire, total=b.cooldown_time, queue=guard.purchase_queue,
		stop={funds=false,borrowed=false,unblock=guard.unblock}}
end

function R.poll(g, w, hit)
	if w.hit or w.spec.used >= w.spec.max_actions then return end
	if not current(g,w) or not route(w.spec) then
		hit("reinforcements_invalid", {slot=2})
	elseif ready(w.button) then
		w.hit = sample(g.store, w.spec)
		if w.hit then hit("reinforcements_ready", w.hit) end
	end
end

local function identical(a, b)
	if type(b) ~= "table" then return false end
	for k,v in pairs(a) do if v ~= b[k] then return false end end
	for k in pairs(b) do if a[k] == nil then return false end end
	return true
end

function R.matches(g, w, guard, casting, moving, stepping)
	if not w or w.running or w.queue ~= guard.purchase_queue or guard.unblock ~= w.stop.unblock
		or not identical(w.spec, guard.reinforcements) or not current(g,w) then return false end
	if w.cast then
		return not casting and w.button.mode == "cooldown" and w.button.cooldown_view.start_ts == w.cast.start_ts
	end
	if w.spec.used >= w.spec.max_actions then return not casting end
	if not route(w.spec) then return false end
	if not w.hit then return not casting and not (ready(w.button) and sample(g.store,w.spec)) end
	-- A pending retreat may go first. Finish only the already issued burst.
	if moving or stepping then return true end
	if not casting or not ready(w.button) or not identical(w.hit, guard.reinforcement_hit)
		or not finite(guard.reinforcement_ts) or math.abs(g.store.ts - guard.reinforcement_ts) > 1e-9 then return false end
	local fresh = sample(g.store,w.spec)
	return fresh and fresh.enemy_id == w.hit.enemy_id and fresh.blocker_id == w.hit.blocker_id
end

function R.cast(g, w, info, btn, x, y)
	local s, store = w.spec, g.store
	if not current(g,w) or btn ~= w.button or not ready(btn) or x ~= s.x or y ~= s.y
		or info.slot ~= 2 or info.id ~= "power_2" or not info.usable then
		return "STALE_PAUSE"
	end
	if not R.terrain(s) then return "INVALID_TERRAIN" end
	local ts, tick = store.ts, store.tick
	btn:fire(x, y)
	-- Power2Button.fire calls PowerButton.fire and set_mode synchronously.
	-- The cooldown clock is store.ts, which can differ from tick_ts.
	if not store.paused or store.tick ~= tick or store.ts ~= ts or not current(g,w)
		or btn.mode ~= "cooldown" or btn.cooldown_view.start_ts ~= ts then
		return "UNSETTLED"
	end
	s.used = s.used + 1
	w.cast = {ability_id="power_2",slot=2,x=x,y=y,game_ts=ts,start_ts=btn.cooldown_view.start_ts,
		cooldown_time=btn.cooldown_time,used=s.used}
end

return R
