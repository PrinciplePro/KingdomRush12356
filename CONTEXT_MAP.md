# CONTEXT_MAP.md — Code, contracts and native evidence

Start with [AGENTS.md](AGENTS.md) for safety and [HANDOFF.md](HANDOFF.md) for deployment and recent validation. This page maps the current code to the native symbols behind it. Archive line numbers and prototype IDs in the reference below belong to the inspected desktop 6.4.46 builds. Recheck them after game updates.

[Phases 1–3 passed offline](HANDOFF.md#offline-baseline) at `4ca51a7` with **418/418** tests and 19 unchanged snapshots. The user accepted the [KR1 and KR3 Slot 3 runs](HANDOFF.md#live-acceptance) at `aa02689`. See [live traces](#live-traces) for individual checks. Phase 4 and KR5/KR6 are deferred. P3c remains on hold.

## Where to look

The MCP client starts [server.py](mcp_bridge/server.py) over stdio. [TacticalSession](mcp_bridge/session.py) calls [KRBridgeClient](tactics/bridge_client.py) over NDJSON at `127.0.0.1:18770`. Each title loads [bridge_core.lua](adapters/love2d_common/bridge_core.lua) and its siblings [air.lua](adapters/love2d_common/air.lua), [reinforcements.lua](adapters/love2d_common/reinforcements.lua) and [tower_cards.lua](adapters/love2d_common/tower_cards.lua). The latter loads on demand.

| Question | Owner | First regression tests under `tests/` |
| --- | --- | --- |
| Why did a tool or transport response change? | `server.py` tool definitions, `session.py` orchestration, `bridge_client.py` timeouts | `test_contracts.py`, `test_snapshots.py`, `test_text_snapshots.py`, `test_resilience.py` |
| What stops a cancelled call or a concurrent tool? | [Cancellation and connection ownership](#cancellation-and-connection-ownership), `_cancellable`, `CallCancellation`, `_exclusive` | [test_mcp_cancellation.py](tests/test_mcp_cancellation.py), [test_session_isolation.py](tests/test_session_isolation.py) |
| Which client can write, acknowledge events or release a pause? | `Orders.scope`, `Orders.authorize`, `Orders.handoff`, `Orders.disconnect` | [test_order_ownership.py](tests/test_order_ownership.py), [test_order_connections.py](tests/test_order_connections.py) |
| Which fields reach the player? | [advisor.py](tactics/advisor.py) `summarize_state` and `build_loadout_report`, [common.py](tactics/common.py) `tower_slot` and `top_threats` | `test_batch3b.py`, `test_patch25.py`, `test_patch26.py` |
| Why did a road, choke, rally or range change? | [Routes and map](#routes-and-map), [tower coverage](#tower-coverage), [topology.py](tactics/topology.py), [visualizer.py](tactics/visualizer.py) | [test_tower_geometry.py](tests/test_tower_geometry.py), [test_partial_paths.py](tests/test_partial_paths.py) |
| Why did execution stop or miss a flier? | [Stops and air defense](#stops-and-air-defense), `PAUSE_EVENTS`, `Air.window_reader` | [test_leak_alerts.py](tests/test_leak_alerts.py), [test_air_defense.py](tests/test_air_defense.py) |
| Why is a hero idle or moving? | [Hero activity](#hero-activity), [positioning.py](tactics/positioning.py) | `test_positioning.py`, `test_hero_activity.py`, `test_hero_positions.py` |
| What did this run actually establish? | [Run evidence](#run-evidence), [blackbox.py](tactics/blackbox.py), [notes.py](tactics/notes.py) | `test_batch3a.py`, `test_batch3c.py`, `test_legacy_samples.py`, `test_enemy_immunities.py` |
| Is an order legal and settled? | `TacticalSession.act`, `M.assert_write_allowed`, [native orders](#native-orders) | `test_phase1b.py`, `test_batch2.py`, `test_sunray.py` |
| What can a standing order do? | [Standing orders](#standing-orders), [executor.py](tactics/executor.py), [session.py](mcp_bridge/session.py) | [test_standing_orders.py](tests/test_standing_orders.py), [test_standing_orders_lua.py](tests/test_standing_orders_lua.py), [test_purchase_queue.py](tests/test_purchase_queue.py) |
| Is this pause safe to take over or resume? | `Executor.initial_guard`, `_check`, `take_block`, [pause evidence](#run-evidence) | [test_order_guards.py](tests/test_order_guards.py), [test_order_boundaries.py](tests/test_order_boundaries.py) |
| Was a write rejected, left uncertain or interrupted by a watch? | `TacticalSession._order_write`, `M.dispatch_request`, `Orders.sample` | [test_order_settlement.py](tests/test_order_settlement.py), [test_order_watches.py](tests/test_order_watches.py) |
| How does a retreat bind and confirm its target? | [Hero retreat](#hero-retreat), [retreat.py](tactics/retreat.py), [bridge_core.lua](adapters/love2d_common/bridge_core.lua) | [test_hero_retreat.py](tests/test_hero_retreat.py), [test_hero_positions.py](tests/test_hero_positions.py) |
| Which enemies qualify and what proves the cast? | [Conditional reinforcements](#conditional-reinforcements), [reinforcements.py](tactics/reinforcements.py), [reinforcements.lua](adapters/love2d_common/reinforcements.lua) | [test_reinforcements.py](tests/test_reinforcements.py) |
| Why did a KR3 hero spell fail or show a different cooldown? | [KR3 hero spells](#kr3-hero-spells), `ultimate_rejection`, `ultimate_cooldown` | [test_kr3_ultimates.py](tests/test_kr3_ultimates.py), [test_kr3_ultimate_targets.py](tests/test_kr3_ultimate_targets.py) |
| Can the hero spell hit a flier? | `Air.ability`, `controller_air`, [native interactions](#kr3-hero-spells) | [test_kr3_air_interactions.py](tests/test_kr3_air_interactions.py) |
| Where are prices, receipts, concurrent income and cooldowns checked? | [Purchase mechanics](#purchase-mechanics), [purchases.py](tactics/purchases.py), [native orders](#native-orders), [P2 contract](P2_PURCHASE_QUEUE.md) | `test_purchase_queue.py`, `test_phase1b.py`, `test_phase2.py`, `test_batch1.py`, `test_batch3b.py`, `test_batch3c.py` |

[tests/support/paths.py](tests/support/paths.py) resolves the read-only executable and `lua51.dll` under `D:\SteamLibrary\steamapps\common`. Title adapters supply game IDs and ability specs. The active roster and usability come from the battle.

| Adapter | Steam AppID | Install folder | Power slots | Save folder under `%APPDATA%` |
| --- | --- | --- | --- | --- |
| [kr1](adapters/kr1/kr_ai_bridge.lua) | `246420` | Kingdom Rush | Rain, reinforcements | `kingdom_rush` |
| [kr2](adapters/kr2/kr_ai_bridge.lua) | `458710` | Kingdom Rush Frontiers | Rain, reinforcements | `kingdom_rush_frontiers` |
| [kr3](adapters/kr3/kr_ai_bridge.lua) | `816340` | Kingdom Rush Origins | Thunder, reinforcements, hero spell | `kingdom_rush_origins` |

## Live traces

Use the two local directories in [live acceptance](HANDOFF.md#live-acceptance). Call numbers refer to `NNN.trace.json` within each run. Start with `report.md` for the linked observations and `audit.json` for reconciliation against the blackbox.

- **KR1 [pause evidence](#run-evidence).** Calls 000 and 001 omitted orders and passed an empty list respectively. Neither added `pause_tick`. In 005, `pause_tick=4039` preceded the handoff at `tick=4041`. The new `other_pause_reasons=["build_complete"]` stopped the next purchase and resume. In 015, an early warning at 220 nodes aligned `leak_danger` with `reinforcements_ready`. No automatic action or resume followed. Call 017 restored 30/10.
- **KR1 [standing orders](#standing-orders).** Calls 017 and 018 confirmed a reinforcement and a retreat. Calls 006, 008 and 020 paired purchases with retreat, unblock and reinforcements respectively. At the isolated `tower_blocked` stop in 072, call 073 returned without advancing on a 0.10 s budget. Call 074 used `take_block` with a fresh 0.58 s budget, confirmed both releases without an initial unpause and charged 10 settlement ticks before one resume.
- **[Connection ownership](#cancellation-and-connection-ownership).** See KR1 `007.checks.json` and `013.checks.json` and KR3 `008.checks.json` for concurrency and cancellation. Each `socket_drop/record.json` captured an abrupt disconnect separately. KR1 paused at tick 18004 and KR3 at 2018. KR1 075 and KR3 009 exercised fresh authorization.
- **KR3 [hero spell](#kr3-hero-spells).** Compare `000.out.json` and `005.out.json` with `005.gate.json` for the views before the first cast. Calls 006, 007 and 010 cover MCP rejection, `INVALID_TERRAIN` and manual casting respectively. Compare `native_reference.json` and `cooldown_audit.json` for controller and elapsed-time evidence.

## Cancellation and connection ownership

Phase 2 (`128ec07`) keeps all four MCP signatures and the synchronous Python API.

- [server.py](mcp_bridge/server.py) wraps each tool in `_cancellable`. AnyIO passes a per-call [CallCancellation](tactics/bridge_client.py) to the worker. Trace `_wait` and `TacticalSession._call_bridge` before initial unpause, during polling and tower card reads, and before writes and resumes. Cancellation interrupts waits and shuts down only the socket bound to that request. The worker owns buffer and connection cleanup. If cancellation interrupts an in-flight write, record unknown settlement. Never retry the write or resume the game automatically.
- [session.py](mcp_bridge/session.py) uses `_exclusive` across `observe`, `inspect`, `act` and `execute`. A second call on the same session fails immediately with `SESSION_BUSY`, including reads. The lock covers the socket, `_running_config`, `_recorder` and `_last_event_seq` through cleanup.
- In [bridge_core.lua](adapters/love2d_common/bridge_core.lua), `handle_configure_auto_pause` binds `Orders.scope` to the connection and battle for all 15 nonempty combinations. `take_block` enters `stopped` directly. Other guarded calls move from `configured` to `running` and then `stopped`. `Orders.owned_by` also supports offline `M.dispatch_request(req)` with a nil client. Legacy advances retain disconnect protection without exclusive order ownership.
- `Orders.authorize` rejects another connection's writes, `set_paused`, `configure_auto_pause` and `get_events` with `ack_seq` as `ORDER_BUSY`. The owner keeps its orders. A copied or expired `pause_guard` fails with `STALE_PAUSE`. Raw `ping`, `get_state` and `get_events` without an acknowledgement remain available.
- `Orders.handoff` retires private watches on the stopped owner's first event page. Ownership stays in `draining` until the owner acknowledges the last sequence read or receives an empty, caught-up page. `Orders.prune` drops stale battle ownership. See [event recording](#run-evidence).
- `close_client` calls `Orders.disconnect` for the departing connection. Only a running owner in the same active battle can trigger a pause. Require numeric Slot 3, an unpaused board and no pause menu, notification or `gui_hidden`. Set `store.paused` and `M.tracker.was_paused` without inventing `last_auto_pause`. Disconnect after normal handoff leaves the board alone.

## Standing orders

The accepted baseline includes P1 `tower_unblock` at `438e172`, P2 `purchase_queue` at `1f5ae20`, P3a `hero_retreat` at `664b783` and P3b `reinforcements` at `48164f0`. Preserve each order and their combined behavior. See the [P2 contract](P2_PURCHASE_QUEUE.md), [P3a acceptance](HANDOFF.md#p3a-acceptance) and [P3b acceptance](HANDOFF.md#p3b-acceptance).

Phase 1 (`4e5fbb3`) routes every nonempty combination through `Executor.probe` and `initial_guard`. A lone `tower_unblock` uses `order_probe` to read `simulation_ts`. Require a safe paused board and valid clocks. Only a current, isolated `tower_blocked` stop permits `take_block`. Omitted, null and empty orders retain the legacy wire requests, results and blackbox format.

| Owner | What to trace |
| --- | --- |
| [server.py](mcp_bridge/server.py), [executor.py](tactics/executor.py), [purchases.py](tactics/purchases.py) | Only `execute` takes `StandingOrders`. `validate_orders` returns a list with at most one of each type, or `None` for omitted, null or empty orders. `TowerUnblock`, `PurchaseQueue`, `HeroRetreat` and `Reinforcements` are strict models. `TowerPurchase` and `PowerPurchase` discriminate by `cmd`. The P0 [baseline script](scripts/standing_orders_baseline.py) still uses `pause_conflict` with its [historical counting rules](tests/test_standing_orders_baseline.py). |
| [session.py](mcp_bridge/session.py) | `TacticalSession.execute` rejects non-null `gold_trigger` with a queue and non-null `hero_low_hp` with retreat, including zero. P1 requires `tower_blocked`. P3a and P3b require all six [protective stops](HANDOFF.md#p3a-acceptance). `act` rejects private reinforcement guards. `_advance` checks the battle, numeric slot and UI. `_arm_auto_pause` sends the epoch and guard. `_advance_to_stop` keeps a single wall deadline and preserves the event cursor through internal reads. |
| [executor.py](tactics/executor.py) | `initial_guard` checks capabilities, retreat and reinforcement bindings, queue head and block takeover. `_check` checks all pause reasons, epoch, tick, events, lives and pending targets. `next_step` prioritizes a witnessed retreat, reinforcement cast, click burst, purchase, then resume. `accept` verifies receipts. Purchases, retreats and casts also require a matching fresh board. `report` separates confirmed actions, remaining authority and handoff. |
| [bridge_client.py](tactics/bridge_client.py), [bridge_core.lua](adapters/love2d_common/bridge_core.lua) | Internal `get_state` probes expose unrounded `simulation_ts`. Check `guarded_purchases` for a queue and `guarded_reinforcements` for P3b. A missing capability yields `GUARD_UNAVAILABLE` even if P1 supports `guarded_pause`. Follow `matches_frame`, `matches_pause`, `matches_head`, `guard_purchase`, `handle_set_paused` and `M.dispatch_request`. |
| [session.py](mcp_bridge/session.py), [blackbox.py](tactics/blackbox.py) | `_order_write` sends once, rereads after purchases, retreats and casts and records native evidence even on failure. `record_action` tags the trigger, simultaneous reasons and receipt only for `source="standing_order"`. Ordinary `act` retains its original format. One decision can span several internal stops. |

**Settlement and watches.** `_order_write` accepts `write_rejected=true` only on a matching error response that proves a pre-write veto. A missing receipt or failed confirmation leaves settlement unknown. Preserve any `head_unconfirmed`, `move_unconfirmed` or `cast_unconfirmed` flag and never replay. `Orders.sample` isolates private watch failures, preserves native alarms and reports `WATCH_ERROR` in `standing_order_error`. Clear failed watches and stop automatic action.

**Stop ownership.** P1 can handle clickable `tower_blocked` stops. P2 can handle its active `gold_threshold` and a borrowed `build_complete`. P3a requires its own `hero_low_hp` evidence. P3b owns only a private `reinforcements_ready` match. Check the primary reason and every `other_pause_reasons` entry before acting. A conflict vetoes all actions and resume. Recheck after each write, including risks witnessed during settlement. A leak alert always hands back. Process authorized retreat, reinforcement, clicks and FIFO purchases in order. Requote after clicks. A releasing target still marked blocked must hand back `TOWER_BLOCKED`.

**Time accounting (fix B).** `Executor.start` normally anchors the deadline to the initial unpause receipt. Taking over an isolated block at its original tick skips that unpause. `initial_guard` sets the new deadline from `simulation_ts` and `handle_configure_auto_pause` resets `M.tracker.run_start_tick_ts` to the current `store.tick_ts` for `take_block`. Settlement polls retain this start. Every guarded resume uses only the remaining time after the actual microsteps. See `CombinedOrders.test_take_block_starts_a_new_budget_but_charges_every_settlement_tick` in [test_purchase_queue.py](tests/test_purchase_queue.py).

**P1 release evidence.** In `bridge_core.lua` follow `is_modifier_clickable_on_tower`, `is_modifier_releasing`, `build_tower_block_info`, `handle_click_entity` and `M.tracker.blocked_towers`. A successful receipt requires `still_clickable=false` plus a confirmed clear or witnessed native release. The `click_releases` weak table uses modifier objects. Vez'nan's expired `hold` keeps its proxy, and timed expiry also plays `remove`. The sprite alone cannot prove click success. A tower can still report `blocked=true` during an accepted release. Recheck that tower before any economic write. See [native details](#combat-towers-and-interactions).

### Hero retreat

- [HeroRetreat and Retreat](tactics/retreat.py) validate `hero_id`, `hp_lte`, `to` and `max_actions=1`. Bind either exact coordinates or one tower entity, holder, location and resolved offset. `path_index` can constrain front or back. An existing low-HP condition hands back immediately. `Retreat.check` requires the native `retreat_hit` for the named living hero. Keep all six [required protections](HANDOFF.md#p3a-acceptance).
- In [bridge_core.lua](adapters/love2d_common/bridge_core.lua), follow `Retreat.probe`, `Retreat.resolve`, `Retreat.matches` and `handle_move_hero`. Settlement records a crossing even during a click burst or purchase. Unowned danger takes precedence. The guarded write rechecks the stopped frame and exact destination.
- `validate_hero_move_dest` gives each strict path lookup a fresh `grid_db.waypoints_cache`. The grid caches by cell while retaining the previous exact endpoint. Restore the original reference immediately after `pcall`, including failure. `collect_hero_positions` uses the same isolation per candidate. Ordinary manual movement keeps its native cache behavior.
- `Retreat.verify_receipt` and `Retreat.confirm` compare the native rally coordinates, identity, low-HP evidence and stopped board. `move_accepted` confirms the rally order only. Inspect the current hero if `move_unconfirmed` is set. Never replay. `hero_ready` or another natural stop returns the decision to the caller.

### Conditional reinforcements

- [Reinforcements and ReinforcementWatch](tactics/reinforcements.py) require `ability_id="power_2"`, integer `slot=2`, a condition, `path_index`, `node_min`, `node_max`, `x`, `y`, `radius`, `min_enemies` and `max_actions` (1–8). `Executor.probe` sends the spec at entry and `reinforcement_probe=True` for later reads. An already ready match returns control at the entry tick.
- [reinforcements.lua](adapters/love2d_common/reinforcements.lua) checks an active path, inclusive node range and circular world-space zone together. `qualifies` excludes dead, limbo, flying (`vis.flags & F_FLYING`) and unblockable (`vis.bans & F_BLOCK`) enemies. `blocked_ground` verifies a living friendly soldier in `enemy.blockers`. `ground_intercept` requires empty blockers, no stun and positive `motion.max_speed`. Sampling does not consume leak alerts.
- Follow `R.probe`, `R.bind`, `R.poll`, `R.matches` and `R.cast`. Check `path_db:valid_node_nearby(x,y,nil,NF_RALLY)` and `grid_db:cell_is_only(x,y,bit.bor(TERRAIN_LAND,TERRAIN_ICE))` before advancing and casting. Preserve the exact point. Never invoke the level's `fn_can_power`. Bind the original `Power2Button.fire` and reject aliases of buttons 1 and 3.
- In [bridge_core.lua](adapters/love2d_common/bridge_core.lua), `Orders.sample` evaluates the watch after native alarms, including during guarded settlement. `matches_pause` rechecks the stopped frame. Trace [watch cleanup and event handoff](#cancellation-and-connection-ownership) with the [shared reinforcement fixture](tests/support/reinforcements.py).
- All three desktop archives use `all-desktop/game_gui.lua` → `Power2Button.fire` L2045–2065 → `PowerButton.fire` L1935–1938 → `PowerButton.set_mode` L1878–1900. The paused button synchronously enters cooldown with `cooldown_view.start_ts = store.ts`. The bridge derives `usable=false`. Keep the cast clock distinct from the `tick_ts` budget. No confirmation ticks are needed.
- `ReinforcementWatch.verify_receipt` and `Executor.confirm_cast` reconcile the trigger, point, event cursor, tick and cooldown against a fresh paused board. `cast_confirmed` proves consumption only. An uncertain write sets `cast_unconfirmed`, records unknown settlement and ends authority without retry. See [offline tests](tests/test_reinforcements.py) and [live evidence](HANDOFF.md#p3b-acceptance).

## Purchase mechanics

Manual `act` and explicit queues share native handlers. The following extra checks apply to queued purchases.

1. **Bind the FIFO head.** [Purchases.quote](tactics/purchases.py) reads `serialize_tower` output, including unaffordable options that the digest can omit. Match one exact string `holder_id`, entity, menu action, template or power, lock state and rank. `resolve_upgrade_price` follows the construction template to its target. Reprice the same option before each step. Require `price <= max_price` and `gold >= price + reserve_gold`.
2. **Arm the next stop.** `Executor._arm_queue` and Lua `queue_wait` distinguish funds from construction. `handle_set_paused` validates the head and atomically commits the threshold, completion mode, remaining time and unpause. It rearms `gold_threshold_armed` even when the threshold is unchanged or already met. A quoted free item can wake a funded queue at zero. Ordinary zero still disables the threshold.
3. **Separate construction from payment.** A settled build can return a new `build_animation` entity. Borrow `build_complete` for the matching holder only when the caller did not request it. `poll_events_and_auto_pause` records unrelated completions without waking that borrowed wait. Check the completed entity and menu again. Explicit completion always hands back. `end_queue_wait` clears the internal threshold and only the borrowed listener. A drained queue continues within the original budget.
4. **Preserve power evidence.** Before each `buy_tower_power`, a targeted `tower_details=True, cards_only=True` read re-enters the stop and quote checks. `BlackboxRecorder._record_towers` saves `_first_cooldowns` and `record_action` attaches `first_cooldown_sec` to eligible first ranks. Higher ranks use the incremental price.
5. **Confirm before dequeue.** [Quote.settled and Purchases.confirm](tactics/purchases.py) require the receipt, matching target and replacement or rank, exact amount, fresh board, clock and event sequence. Recheck `spent` on the result and the fresh tower for builds, ordinary upgrades and powers. Inspect the live tower and balance before reauthorizing an unconfirmed head. A lost receipt is `RECEIPT_UNAVAILABLE`. Inconsistent evidence is `UNSETTLED`. Neither authorizes a retry.

### Concurrent income (fix A)

The three inspected desktop builds share `all/systems.lua` (SHA-256 prefix `61456985c3c9`). [bridge_core.lua](adapters/love2d_common/bridge_core.lua) keeps payment state only from a successful `guard_purchase` through the synchronous handler. Follow `expect_debit`, `enemy_income`, `pulse_sim_ticks` and receipt assembly in `M.dispatch_request`.

| Native boundary | What the bridge verifies |
| --- | --- |
| `tower_upgrade` L797–812 | `tower-upgraded(new, old)` identifies the replacement pair **before** the charge. The native price comes from the build target, upgrade or old holder's `unblock_price`. A blocked foundation uses an explicit `upgrade_tower` with `tw_unblock`. The fee does not increase the new holder's `spent`. |
| `handle_buy_tower_power` | The handler directly deducts the rank price and updates `spent` before the script tick. Its cost already represents the debit. |
| `health` L1141–1142 | The game adds `e.enemy.gold` before emitting `got-enemy-gold(e, amount)`. Validate the entity, amount and credited balance. |
| `goal_line` L1478–1480 | `enemy-reached-goal(e)` arrives before the lives change and credit. Verify the balance in that order. A concurrent life loss still vetoes follow-up actions. |

Count each enemy once per purchase. Check the wallet after each native microstep. For a guarded build or upgrade, add verified income back to net spend to obtain gross cost. Require `cost == price` and `gold_after == gold_before - cost + gold_income`. The receipt and confirmed row omit `gold_income` when zero. A confirmed positive debit interrupts the idle-gold window even if income offsets it. Unexplained changes, duplicate signals, missing debits and overcharges fail closed.

**Regression entry points.** [test_purchase_queue.py](tests/test_purchase_queue.py) covers native transitions, authorization, settlement faults, threshold reuse, combined orders and failure handoff. [native_exchange](tests/support/luajit.py) keeps one VM across requests and loads the shipped `hump.signal` dispatcher. The fixture drives the clock, entity queues, UI, transport and stimuli. [test_snapshots.py](tests/test_snapshots.py) uses a simulated replacement loop. [test_batch1.py](tests/test_batch1.py), [test_kr1_kr2.py](tests/test_kr1_kr2.py), [test_batch3b.py](tests/test_batch3b.py) and [test_batch3c.py](tests/test_batch3c.py) cover completion edges, menus, cooldowns and attribution. [test_contracts.py](tests/test_contracts.py) requires test modules to import `tests.support` helpers and forbids borrowing from other test modules.

## Routes and map

- `bridge_core.lua` → `collect_paths(store)` emits one complete centerline from `path_db.paths[pi][1]`. Keep `ni = 1..node_count`, including the approach outside the screen. Clamp to `path_end_node` and the pickup of a matching tunnel connection. For a nonempty path, `waypoints[#waypoints].ni == node_count`. `next_path_index` and `remaining_after_path_px` describe continuation without drawing a line across a portal.
- `active` governs analysis. `start_node` comes from `path_start_node[pi]` with fallback 1 and governs framing only. `_build_sampled_paths` resamples active centerlines. Striding through the native nodes before this step cuts bends and loses short intersections.
- `TacticalSession._wait_for_stop` passes the initial `event_epoch` as `poll_epoch` on intermediate `execute` reads (default 0.12 s). Lua omits `paths` only in a running battle with the same epoch and no pause, menu, notification or outcome. `record_poll` needs no geometry. Fresh reads, battle changes and in-battle stop frames get current paths. Do not cache a previous battle's paths.
- `render_tactical_map` uses `_visible_waypoints` for bounds and the first visible `S#` / `!S#` entrance before clamping and merging labels. Framed bounds include edge towers, heroes and rally points and exclude incoming enemies. Legacy paths without `start_node` keep all nodes. Roads use 2× antialiasing and `40 × scale` width clamped to 10–44 px. The horizontal bar spans 150 world units or 50 on narrow maps. No range rings on empty slots.

## Tower coverage

Use `inspect(target="tower", holder_id="T09")` with the actual observed ID. Preserve leading zeros. Omitting the filter returns all towers. `observe` and `inspect(target="topology")` use a planning radius of 160 on ordinary empty slots. `analyze_tower_upgrade_ranges` evaluates the current tower and immediate legal options, including unaffordable ones. No future upgrade tree is inferred.

| Meaning in `upgrade_analysis` | Current tower | Each `build_options[]` or `upgrade_options[]` item |
| --- | --- | --- |
| Roads and deduplicated length | `current_covered_paths`, `current_covered_length` | `covered_paths`, `covered_length` |
| Per-path lengths for a range | `current_coverage_by_path` | `coverage_by_path` |
| Existing rally points under automatic fire | `rallies_covered` | `rallies_covered` |
| A parallel track bypasses the tower | `current_partial_paths` | `partial_paths` |
| Change from the current tower | — | `length_delta` and optional `new_paths` |

- `_walk_covered_road` uses a 0.7 vertical aspect ratio. Path IDs are numbers in arrays and strings in JSON maps. `covered_length` deduplicates shared road in 20-unit cells. Summing rounded per-path values can overcount shared segments. `choke_score` still adds 120 per extra connected component and 30 per junction cell (junction bonus capped at 120). More accurate road geometry can change the ranking.
- Use `fire_origin` and its range when supplied. Otherwise apply the option's `range_offset` or the tower fallback to the holder position and use `attack_range` or `range`. A pure `rally_range` describes reachable road only. Manual aim, blocked towers and construction supply no active fire.
- `rally_points(towers)` supplies existing eligible rallies. `rallies_covered` lists the other holders within the attack ellipse in sorted order. In the reverse direction, `rally_candidates[].covered_by` lists towers covering a proposed point. `heroes[].rallies_in_range` uses the hero's basic attack. Omit `rallies_covered` when empty.
- Only tower detail passes the path boundaries to `tower_cards.lua` → `partial_paths`. For each active route, `utils.is_inside_ellipse` must hit at least one center-track node and zero nodes on at least one other existing, nonempty track. Scan each track only through the same `node_count`. One-track paths cannot trigger this warning. Parallel node arrays stay in Lua.
- Python intersects the warning IDs with the corresponding `covered_paths`, keeps ascending unique IDs and drops empty results. The session strips raw duplicates. Ordinary `observe`, topology, `execute` and `buy_tower_power` preflight (`cards_only=True`) skip this scan.
- Partial fire can still soften a wave. Avoid relying on it alone for the last defense or anti-air. The flag gives no fixed miss rate and no guarantee that two towers cover different tracks. An upgrade can remove a blind spot without adding `new_paths`. A missing warning alone proves neither reach nor damage.

## Stops and air defense

- `PAUSE_EVENTS` in `session.py` defines the 12 names accepted by `pause_on`. All default on except `hero_level_up` and `build_complete`. Supplying a list replaces the defaults, including `[]`. Time, gold and low HP have separate parameters. `hero_ready` arms below 45% HP and fires once on recovery to at least 85%. `next_wave_ready` fires once per new skull flag after wave 1 starts. To change the list, align the session, client, Lua switches, tool description and `test_contracts.py`.
- `_arm_auto_pause` and Lua `LEAK_DEFAULTS` use warning/critical node thresholds of 30/10. Overrides persist within one battle and reset on retry or a new stage. ETA thresholds default to 5/2 seconds on each `execute`. Zero disables that timer. `leak_critical_eta=0` alone disables both timers. Check `execute_configs[].effective` for inherited values.
- `leak_danger` can fire on nodes **or** time. Warning uses `aa_window_sec` when available for a flier, otherwise exit `eta_sec`. Critical always uses exit ETA for its time check. Suppression distinguishes route, air/ground and severity. A faster threat can overtake the previous leader. Control or retreat can rearm alerts. Threshold edits alone do not rearm a stationary unit.
- `air.lua` resolves `can_hit_air` from enabled attacks, projectiles and ability templates, including capped reinforcement aliases. Missing evidence stays unknown. `topology._air_coverage` estimates automatic basic tower coverage along active centerlines and their continuations. `exit_gap_px` measures the uncovered tail when known. `Air.window_reader` instead checks the flier's own track through the last covered node, sharing the scan only within a poll. These estimates cannot guarantee a shot or kill.
- KR1/KR2 `strike_targets[].rain_target.lead_pos` is a terrain-checked estimate of the first impact, subject to scatter. A read must never invoke `level:fn_can_power` because it can mutate the level. For flying leaks, attribution uses `ready_air_abilities` and preserves the raw ready list. Check actual order receipts before inferring a missed cast.

## KR3 hero spells

Phase 3 (`4ca51a7`) keeps `power_3` permanently manual through `act` with `cast_ability`. In [bridge_core.lua](adapters/love2d_common/bridge_core.lua), trace `get_primary_gui_hero`, `inspect_ability` and `handle_cast_ability`. All 16 heroes use `target_mode="point"`, including Wilbur. The [KR3 LuaJIT fixture](tests/support/kr3_ultimate.py) exercises the native controllers and button at ranks 0 and 3.

**Target checks.** Only the native `controller.can_fire_fn(controller, wx, wy, store)` can approve the point. After a veto, [ultimate_rejection](adapters/kr3/kr_ai_bridge.lua) classifies it using `kr3/game_templates.lua` and `kr3/game_scripts.lua`.

- Eleven terrain or path predicates yield `INVALID_TERRAIN`. Reg'son, Lynn and Durax require an eligible clickable enemy and yield `NO_VALID_ENEMY`. Lynn shares Reg'son's predicate (templates L6365). Durax excludes fliers.
- Rag checks `P:valid_node_nearby(x, y, nil, NF_RALLY)` and `GR:cell_is_only(x, y, TERRAIN_LAND)` first (scripts L5763–5774). A failed point check yields `INVALID_TERRAIN`. A valid point with no eligible ground enemy on land yields `NO_VALID_ENEMY`. The enemy's own terrain belongs to the enemy check.
- Wilbur's native predicate accepts the point (scripts L7911). An unrecognized veto yields `INVALID_TARGET`. A validator exception stops the cast with `INTERNAL_ERROR`.

**Cooldown.** `ultimate_cooldown` in `bridge_core.lua` serves both the hero and ability views. Before first cast, use a positive initialized controller cooldown only when the button still shows the two-second placeholder, has no start timestamp and is outside cooldown. During cooldown use the native button and `store.ts` (`all-desktop/game_gui.lua` L1859, L2089–2103). Check `inspect(target="loadout")` for `cd_total`. Compact `observe` shows only the remaining time as `cd_rem` in [advisor.py](tactics/advisor.py).

**Air targets.** [Air.ability](adapters/love2d_common/air.lua) calls `controller_air` for the following cases. Check the update script and child attack evidence. Missing or mixed evidence stays `nil` and is excluded from `ready_air_abilities`.

| Hero | `can_hit_air` | Native evidence |
| --- | --- | --- |
| Arivan | `true` | The direct area hit bypasses inherited `damage_bans` (scripts L3566–3590). |
| Wilbur | `true` | Spawned drones acquire and hit fliers through `custom_attack` (L7915–7923, L7981–8061). |
| Denas | `false` | The summoned guards have melee attacks only (L2589–2606). |
| Faustus | `nil` | The script creates dragons without a controller template link to a verified active attack. |
| Lilith | `nil` | The random meteor branch can hit air. The angel target filter excludes fliers. |
| Phoenix | `nil` | The trigger excludes fliers even though the blast's `damage_vis_bans` allows them. |

[Native interaction tests](tests/test_kr3_air_interactions.py) trace damage to `enemy_perython` from Arivan and Wilbur. Denas's guards expire without hitting the flier and can block and damage `enemy_gnoll_reaver` on the ground.

## Hero activity

- `classify_hero_state` uses rally orders, waypoints, velocity and motion animations. A stationary shot can clear `motion.arrived`. `track_hero_activity` separates idle time, hostile contact and recent support. `xp_stalled_sec` independently requires a levelable hero and 12 combat seconds without XP. `no_contact_sec` can appear from 8 s. The blackbox records `HERO_NO_CONTACT` from 12 s. Frozen reads add no time.
- `collect_hero_positions` validates candidates only at eligible Slot 3 pauses. It tests friendly attack ellipses **before** consuming the budget of 32 checks and 16 candidates. It interleaves roads and probes between samples. The bounded stride here is intentional and independent of full-resolution `collect_paths`.
- `position_hint.order` is one optional move at an existing stop. `ranged_pressure` takes precedence over `idle_xp`. Check travel or teleport timing, attack windows, cover from friendly towers and death explosions. Leak or life-loss stops, imminent exits and the 12 s after a move or rally suppress suggestions. No automatic orders or extra pauses.
- `move_hero` accepts coordinates or `near_tower`, optional `hero_id` and `offset` (`front` toward incoming enemies, `center` default, `back` toward the exit). `path_index` disambiguates branches. Check the resolved point after terrain fallback.

## Run evidence

- `get_events` pages carry a battle `event_epoch`. `TacticalSession._sync_state_and_events` drains 200 rows per page and advances `_last_event_seq` only after any required [owner acknowledgement](#cancellation-and-connection-ownership) succeeds. Explicit replays never acknowledge. The 4,096-entry ring retains 256 recent rows after confirmation. `dropped_events` counts lost unconfirmed events.
- When settlement spans ticks, `Executor.settlement_pause` verifies the original stop. [BlackboxRecorder.record_execute](tactics/blackbox.py) stores optional `decisions[].pause_tick` for that stop and keeps `tick` and `event_seq` at handoff. If the final board is unavailable, `Executor.interrupted_pause` can preserve a receipt-backed `leak_danger` warning with `snapshot_unavailable=true`. It is internal evidence, with no new wire field.
- `inspect(target="enemies")` uses board sightings in this run, including intermediate polls. First sighting can differ from spawn time. No wave table or prior notes seed it. The skull preview follows visibility and seen masks. See the native evidence below for immunities.
- A run keeps `actions`, `events`, `decisions`, `execute_configs` and `analysis`. Each decision's `config` is zero-based. Match `event_seqs` at the same tick and inspect `analysis.leak_events[].before_loss` for prior warnings, decisions and actions. Treat diagnostics as observations. A ready ability does not prove it could have saved the lane.
- Schema 2 stage notes use `krX_L##_m#_d#.json`. `attempts_count` and `best_stars` span the stage. Keep the last 20 attempts. `note_for_loadout` scopes history and `leak_facts` by `loadout_sig` and summarizes `other_loadouts`. KR1 ignores temporary hero levels and skills. KR2/3 use opening or delayed-deployment levels and ranks. Missing opening data limits reuse. Only effective star upgrades count.
- Observed enemies, representative wave/path samples and mechanics are shared. Legacy aggregates and unverified immunity labels stay isolated in memory on read. `immunity_verified=true` with no `immune_to` means no known tags. Missing evidence preserves the last verified sample. Preserve corrupt notes and surface `NOTE_CORRUPTED`.

---

## Native reference for desktop 6.4.46

### Archive and release hook

The KR3 fingerprint below was recorded on 2026-12-26 (Steam build `24662341`). The launch wrappers use the same release hook in all three titles.

- **Binary**: `Kingdom Rush Origins.exe` (`511,454,539` bytes), **x64 PE**, fused LÖVE archive.
- **Runtime DLLs (all x64)**: `love.dll` (**LÖVE 0.10.2 "Super Toast"**), `lua51.dll` (**LuaJIT 2.0.4**, Lua 5.1 ABI), `SDL2.dll`, `steam_api.dll`, `khttps.dll`, `libcurl-x64.dll`, `OpenAL32.dll`, `mpg123.dll`.
- **Embedded ZIP**: `1,714` entries (`_assets/`: 1,375; `kr3/`: 184; `all/`: 63; `lib/`: 45; `kr3-desktop/`: 25; `all-desktop/`: 16; 6 root `.lua` files).
- **Lua Script Format**: **549 / 549 `.lua` files are unstripped LuaJIT 2.0.4 bytecode** (`\x1bLJ\x01`, flags `0x00`, `stripped=False`, **unencrypted**). Full chunk names, line info, local/upvalue names, and string constants are intact. LuaJIT seamlessly executes external plaintext `.lua` modules alongside internal bytecode.
- **Globals (`main_globals.lua`, `version.lua`)**: `KR_GAME = "kr3"`, `KR_TARGET = "desktop"`, `KR_PLATFORM = "win"`, `version.identity = "kingdom_rush_origins"`, `version.string = "kr3-desktop-6.4.46"`, `version.build = "RELEASE"` (so global `DEBUG == nil`).

- `all/main_utils.lua` (`parse_args`, L46): Parses CLI flag **`-custom_script <module>`** into `main.params.custom_script` (also supports `-windowed`, `-width`, `-height`, `-log_file`, `-log_level`, `-pause_on_switch`, `-level`, `-diff`, `-mode`, `-screen`).
- `main.lua` (`<top>`, L108): Executes `package.path = package.path .. ";" .. table.concat(paths, ";")`, **preserving `LUA_PATH`** from the process environment at highest priority in Lua's standard loader.
- `main.lua` (`love.load`, L401–404 — **unconditional in RELEASE build**):
  ```lua
  if main.params.custom_script then
      log.error("---- LOADING CUSTOM SCRIPT %s ----", main.params.custom_script)
      require(main.params.custom_script)
      if custom_script and custom_script.init then custom_script:init() end
  end
  ```
- `main.lua` (`love.update`, L426–428 — **unconditional in RELEASE build**): Calls `custom_script:update(dt)` every frame (even while battle simulation is paused!).
- `all/game.lua` has a `custom_script:game_init()` hook in `init_debug`. [test_kr1_kr2.py](tests/test_kr1_kr2.py) also exercises a restart that only increments `store.restart_count`. Keep this fallback.
- `all-desktop/platform_services_steam.lua` L658–671 can relaunch a directly invoked executable and drop arguments. Use the Steam wrappers in [HANDOFF.md](HANDOFF.md#launch-and-reload).

- **LuaSocket**: Embedded in `love.dll` (`socket.core`, `socket.lua`, `socket.tcp`, `socket.bind`, `socket.select`, `ltn12`). Fixed loopback bind `127.0.0.1:18770`, `setoption("reuseaddr", true)`, non-blocking `settimeout(0)` with per-client `\n` NDJSON buffering polled inside `custom_script:update(dt)`.
- **JSON**: Built into archive as `lib/json.lua` (`require("json")` exposing `.encode` / `.decode`).

### Screen, battle and pause gates

- **Live Singletons**: Globals `main` (`main.handler == director`), `director` (`all/director.lua`), `game` (`all/game.lua`); module singletons `require("storage")`, `require("path_db")`, `require("wave_db")`, `require("entity_db")`, `require("data.tower_menus_data")`.
- **Screen Gate** (`kr3-desktop/data/director_data.lua`, `all/director.lua` L704): `director.active_item.item_name` (`"game"` vs `"splash"`, `"slots"`, `"map"`, `"comic"`, `"credits"`, `"kr3_end"`).
- **Battle Running Gate**: `director.active_item == game and game.store ~= nil and game.store.game_outcome == nil`. Victory/defeat sets `store.game_outcome` and emits `game-victory` / `game-defeat` (`all/systems.lua` P#5 L145–328).
- **Pause / Step & ESC Menu Interaction** (`lib/klove/simulation.lua` L79–95; `all-desktop/game_gui.lua` L902–921, L3238–3284): `game.store.paused` (`boolean`) stops `simulation:do_tick()`; `game.store.step = true` advances 1 tick. Native ESC checks `game.game_gui.pauseview.hidden` (not `store.paused`), so AI toggling `store.paused` does not break ESC; guard `set_paused(false)` with `PAUSE_MENU_OPEN` if `not pauseview.hidden`.

The following fields belong to the native store. The compact MCP digest selects and renames fields.

- Metadata: `level_idx`, `level_mode` (`GAME_MODE_CAMPAIGN`/`HEROIC`/`IRON`/`ENDLESS`), `level_difficulty`
- Economy & Progress: `lives`, `player_gold`, `player_score`, `gems_collected`
- Waves & Clock: `wave_group_number`, `wave_group_total`, `waves_finished`, `next_wave_group_ready`, `last_wave_ts`, `tick`, `tick_ts`, `tick_length`, `paused`, `game_outcome`
- `wave_db:get_group(i)` belongs behind explicit wave peek. `next_wave_group_ready` is the source for the normal skull-flag preview.

### Entities and abilities

- **Tower Holders & Towers** (`game.store.entities` where `e.tower ~= nil`):
  - Core fields: `e.id`, `e.template_name`, `e.pos.{x,y}`, `e.tower.{holder_id, type, level, name, price, spent, refund_factor, can_be_sold, default_rally_pos, damage_factor, flip_x}`, `e.tower_holder` (present on empty/blocked slots, e.g., `blocked`, `unblock_price`), `e.barrack` (`rally_pos`, `rally_range`, `soldiers`, `max_soldiers`), `e.powers[k]` (`level`, `max_level`, `price_base`, `price_inc`, `changed`), `e.attacks`.
  - **Dynamic legal options.** `TowerMenu.show` (`all-desktop/game_gui.lua` L5149–5253) uses `tower_menus_data[e.tower.type][e.tower.level]`. The bridge checks both menu and resolved target names against `store.level.locked_towers` and `store.locked_towers`. Sale requires `can_be_sold` and `tw_sell`. Power prices depend on `e.powers[k]` and rank.
- **Paths & Waypoints** (`all/path_db.lua`): `path_db.paths`, `path_db:is_path_active(pi)`, `path_db:get_start_node(pi)`, `path_db:get_end_node(pi)`, `path_db:node_pos(pi, spi, ni)`, `path_db:nodes_to_goal(e.nav_path)`, `path_db:nodes_from_start(e.nav_path)`, `path_db:valid_node_nearby(x, y, factor, flags)`.
- **Enemies** (`e.enemy ~= nil`): `e.id`, `e.template_name`, `e.pos.{x,y}`, `e.health.{hp, hp_max, dead, armor, magic_armor, raw_armor, raw_magic_armor, immune_to}`, `e.nav_path.{pi, spi, ni, dir}`, `e.motion.{speed, max_speed}`, `e.vis.flags` (`F_FLYING` etc.), plus `path_db:nodes_to_goal(e.nav_path)`.
- **Heroes (`heroes: [...]`)**: `game.game_gui:list_heroes()` (`all-desktop/game_gui.lua` L1042–1058) and `game.store.main_hero`: `e.id`, `e.template_name`, `e.pos`, `e.health`, `e.hero.{level, xp, skills}`, `e.nav_rally.{pos, center}`.
- **Abilities (`abilities: [...]`)** (`all-desktop/game_gui.lua` L1878–2103 & L4961–5095):
  - `power_1` is Rain of Fire in KR1/2 and Thunderbolt in KR3. `power_2` is reinforcements. [KR3 hero spells](#kr3-hero-spells) use `power_3` with `point` targeting.
  - Status fields: `mode` (`"ready"`/`"cooldown"`/`"locked"`/`"selected"`/`"default"`), `:is_disabled()`, `cooldown_view.start_ts`, `cooldown_time`, plus `usable` / `unusable_reason` (`HERO_ABSENT` / `HERO_DEAD` / `ABILITY_LOCKED` / `ABILITY_COOLDOWN` / `ABILITY_DISABLED`).

- KR3 Stage 1 campaign uses `manual_hero_insertion`. The original Stage 1 check saw Eridan at wave 5, `power_2` at wave 2, `power_1` at wave 3 and `power_3` at wave 6. Stage 2 has different tutorial gates. Check `abilities[].usable` at wave zero. The bridge reports `unusable_reason` and `cooldown_remaining`. The MCP digest calls these `reason` and `cd_rem`.

- **Wave Ready & Build Animation Quirks** (`all/systems.lua` P#8 L447; `all/templates.lua` L869–882; `all/scripts.lua` P#42):
  - `store.next_wave_group_ready` stores the next wave group **table** (`group_idx`, `interval`, `waves`) when ready, `nil` when not. Early-call bounty: `0` on Wave 1 (`group_idx == 1` / `wave_group_number == 0`), else `ceil(round(max(0, interval/FPS - (tick_ts - last_wave_ts))) * early_wave_reward_per_second * endless_factor)` (`FPS = 30`, `early_wave_reward_per_second = 1` across KR1/KR2/KR3). Encyclopedia seen-mask lives in `store.seen[template_name]` (`slot.seen`); Iron mode (`GAME_MODE_IRON = 3`) hides exact enemy counts (`all/gui_utils.lua` P#8).
  - Building on an empty `tower_holder` spawns a `tower_build_*` (`type="build_animation"`, `build_duration=0.8s`) that deducts gold immediately on tick 1 and replaces itself with the completed L1 tower after 0.8s sim time.
  - The bridge allows up to two paused `game.simulation:do_tick()` steps to settle `tower_upgrade`. The first can deduct and enqueue the replacement, the next can flush it. Normal guarded simulation handles the rest of construction. Check for new risk during [purchase settlement](#purchase-mechanics).

### Combat, towers and interactions

- **Batch 1 Verified KR1/KR2/KR3 Combat & Tower Internals** (empirically verified against all 3 fused `.exe` bytecodes):
  - **Slow effects.** `mod_slow` (`all/scripts.lua` P#122 L4983) directly multiplies `target.motion.max_speed = target.motion.max_speed * this.slow.factor` (and divides on remove). Thus `e.motion.max_speed` is the live slowed speed. `effective_speed` equals `0` when blocked (`#e.enemy.blockers > 0` with live blocker) or stunned (`e.unit.is_stunned == true`, incremented via `e.unit.stun_count`), otherwise raw `e.motion.max_speed`.
  - **Enemy Tags & Immunities** (`all/constants.lua` L106–237; `kr2/game_scripts.lua` P#196): `F_BOSS=32`, `F_MINIBOSS=64`, `F_FLYING=128`, `F_RANGED=2` in `e.vis.bans` indicates ranged untargetability (see immunity evidence below), ranged attacks live in `e.ranged.attacks`, and immunities span both `e.health.immune_to` (`DAMAGE_*`) and `e.vis.bans` (`F_INSTAKILL`/`F_POISON`/`F_POLYMORPH`/`F_STUN`/`F_TELEPORT`/`F_FREEZE`/`F_BLOCK`).
  - **Barrack Respawn & Summoner Rally Gating**: Dead soldier respawn remaining is `max(0, (s.health.delete_after or (s.health.death_ts + s.health.dead_lifetime)) - store.tick_ts)` (`all/systems.lua` P#30 L1133). KR2 `mecha` spawns `soldier_mecha` immediately on build (`can_rally=true`, `total=1`); KR1 `sorcerer` (`elemental`), KR2 `necromancer` (`rider`), KR2 `frankenstein` (`frankie`), and KR3 `druid` (`nature`) require summon power `level > 0` before rallying; mercenary camps (`tw_buy_soldier`) require `#soldiers > 0`.
  - **Refund & Path Activation**: Refund equals `spent` on Wave 0 (`wave_group_number == 0`), else `round(spent * refund_factor)` (`all/systems.lua` P#17 L719). `path_db:activate_path` (`all/path_db.lua` P#24–26) emits no signal, so dynamic mid-battle road unlocks are detected by diffing `path_db:is_path_active(pi)`.

- **Batch 2 Verified KR1/KR2/KR3 Boss, Interactable, Special Tower & Hero Internals** (empirically verified against all 3 fused `.exe` bytecodes; `game_gui.lua`, `systems.lua`, `scripts.lua`, `script_utils.lua`, `game.lua` SHA256-identical across KR1/KR2/KR3 `6.4.46`):
  - **Built-Tower Blocking (`all/script_utils.lua` P#27–28, `game_gui.lua` P#278 L4927)**: `SU.tower_block_inc(tower)` increments `tower.tower.block_count`, sets `tower.tower.blocked = true`, and disables `tower.ui.can_click = false`. Click-to-unblock modifiers exist in KR1 (`mod_jt_tower` P#136, `mod_veznan_tower` P#150) and register via `SU.ui_click_proxy_add(tower, mod)` into `tower.ui.click_proxies`.
  - KR1 `mod_veznan_tower` accepts clicks in `preHold`. On `click_time` expiry the native coroutine enters `hold` with both the proxy and `ui.can_click` still present. Both a successful click and a timed expiry later play `remove` with the proxy detached. The bridge reports `releasing` only after witnessing the transition during a legal click. KR1 `mod_jt_tower` registers its proxy after the initial block, yields after consuming `ui.clicked` and plays `end` on release. Both towers stay blocked until the native coroutine decrements the block count. See [native pause and click tests](tests/test_standing_orders_lua.py).
  - Other KR1/KR2/KR3 tower blockers (`mod_tower_block`, KR1 `mod_blackburn_tower`, KR2 `efreeti_sandblock_tower`/Leviathan tentacle, KR3 Malicia/Mactans/Baj'Nimen/Banshee) are timed-only. Use `modifier.ts` and `modifier.duration` when available. Leviathan can block without a modifier ID or a remaining duration.
  - **Boss Tower Destruction (`all/scripts.lua` P#130, `all/systems.lua` P#17 L713–752)**: `mod_tower_remove` (KR2 Umbra `umbra_tower_remove`, KR3 Spider Queen `mod_eb_spider_tower_remove`) sets `tower.tower.destroy = true`, which `tower_upgrade` handles and emits `signal.emit("tower-removed", old_tower, new_holder)`. Filter strictly on `old_tower.tower.destroy == true and old_tower.tower.sell ~= true` to separate boss destruction from player `sell_tower`.
  - **Generic Tactical Clickables (`game_gui.lua` P#279 L5076–5086)**: Front-door click checks `e.ui.can_click` and sets `e.ui.clicked = true`. Verified tactical targets: KR1 click-unblock modifiers (`tower_unblock`), KR3 `enemy_mactans` (`ui.can_click`, no `enemy` or `health` component) & KR1 dying `eb_jt` (`boss_interrupt`), KR1 `enemy_sheep` (`click_enemy`), KR3 plants (`plant_magic_blossom`, `plant_poison_pumpkin`, `paralyzing_tree`) & `crystal_arcane` (`map_mechanic`; note `crystal_unstable` has no `ui` component and auto-triggers), KR2 `button_steal_dragon_gold` (ready when `not already_stolen` and `dragon.can_steal_gold ~= false`) & L11 `indiana_puzzle_button_a/b/c` during their clickable window. Cosmetic decals carry `delayed_play` / `click_play` and are excluded.
  - **Heroes, Durax Clones, Special Modes, Cutscenes & Multi-Page Popups**:
    - `game_gui:list_heroes()` (`game_gui.lua` P#53 L1045) misses runtime-spawned clones like KR3 `hero_durax_clone` (`e.clone = {ts, duration}`, `kr3/game_templates.lua` L5888), so hero enumeration unions `list_heroes()` with `store.entities` (`e.hero ~= nil`), sorting primary heroes before clones and skipping `hero_died` auto-pause on clone expiry.
    - Hero revive countdown derives from `h.health.delete_after` (or `death_ts + dead_lifetime`) vs `store.tick_ts` (`all/systems.lua` P#30 L1133), with fallback to `game_gui.heroes[i].death_start_ts` vs `store.ts` (`game_gui.lua` P#110 L1828). Active hero skills map via `timed_attacks.list` / special `melee.attacks` / `ranged.attacks` (`xp_from_skill`, `animation`, `ts`, `cooldown`).
    - Special mode metadata (`all/systems.lua` P#3 L100–103): `store.level.max_upgrade_level`, `store.level.locked_towers`, and `store.level.locked_hero` (`hero_enabled`).
    - Boss cutscenes (`hide-gui`, `game_gui.lua` P#80–81 L1336–1375) set `game_gui.manual_gui_hide = true` while simulation ticks advance; multi-page notifications (`game_gui.lua` P#227–232 L4384–4484) chain via `notiview.show_next`, which clearing before `notiview:hide()` dismisses cleanly in one call.

### Challenges, progression and hero templates

- **Patch 2.5 Verified KR1/KR2/KR3 Meta-Upgrades, Modes & Tower-Lock Internals** (empirically verified against all 3 fused `.exe` bytecodes; `all/systems.lua` `61456985c3c9`, `all/constants.lua` `41574108be63`, `all/wave_db.lua` `f1e930e68079` SHA256-identical across KR1/KR2/KR3):
  - **Game Modes & Initial Lives** (`all/constants.lua`, `all/systems.lua` P#3 L128–137): `GAME_MODE_CAMPAIGN=1` (`20` lives), `GAME_MODE_HEROIC=2` (`1` life), `GAME_MODE_IRON=3` (`1` life), `GAME_MODE_ENDLESS=4` (`wave_db:initial_lives() or 10`).
  - **Star Upgrades Table & Exact Key Names** (`kr1/upgrades.lua`, `kr2/upgrades.lua`, `kr3/upgrades.lua`):
    - **KR1 & KR2** `upgrades.display_order`: `archers`, `barracks`, `mages`, `engineers`, `rain`, `reinforcements` (`power_1` → `rain`, `power_2` → `reinforcements`).
    - **KR3** `upgrades.display_order`: `archers`, `barracks`, `mages`, **`rocks`** *(not `stones`)*, **`thunder`**, `reinforcements` (`power_1` → `thunder`, `power_2` → `reinforcements`, `power_3` → hero ultimate).
  - **Challenge Clamping Lifecycle** (`all/systems.lua` P#3 L55–116, `upgrades.lua` `set_levels`/`has_upgrade`/`get_upgrade`/`patch_templates`): Engine loads raw save levels via `upgrades:set_levels(deepclone(slot.upgrades))` into `upgrades.levels`, then calls `upgrades:patch_templates(store.level.max_upgrade_level)` which sets `upgrades.max_level`. Both `has_upgrade` and `get_upgrade` enforce `u.level <= levels[u.class]` AND `u.level <= max_level`, so effective level is `min(raw, cap)` when `cap ~= nil` (`0` when `cap == 0`, uncapped when `cap == nil`).
  - **Base Family & Tier Locks** (`kr*/data/tower_menus_data.lua`, all KR1/KR2/KR3 `level*_data.lua` / `level*.lua`): Iron Mode locks base tower families via `tower_build_archer` / `tower_build_barrack` / `tower_build_mage` / `tower_build_engineer` (KR1/KR2) or `tower_build_rock_thrower` (KR3) matching `tower_menus_data.holder[1]`; tier/T4 locks appear as `tower_*_2`, `tower_*_3`, and T4 template names inside `store.level.locked_towers`.

- **Patch 2.6 Verified KR1/KR2/KR3 Hero Profile, Progression, i18n & Combat-State Internals** (empirically verified against all 3 fused `.exe` bytecodes & 53 instantiated hero templates):
  - **Combat Panel & Anti-Air Semantics** (`kr*/game_templates.lua`, `all/constants.lua`): Survival/mobility read from `health.{hp_max, armor, magic_armor, dead_lifetime}`, `motion.max_speed`, `bit.band(vis.flags, F_FLYING)`, and `teleport` (`not teleport.disabled`). **Crucial KR1/KR2 quirks**: (1) KR1 melee attacks carry `vis_bans = 0` yet melee units never engage flying enemies — `can_hit_air` MUST check only non-disabled ranged / projectile `timed_attacks` with `max_range > 0` and non-empty `bullet`; (2) KR1 `hero_bolin` stores its basic ranged shot in `timed_attacks.list[1]` (`shotgun_bolin`, `max_range=180`); (3) KR2 `hero_beastmaster` has a dummy `ranged.attacks[1]` (`max_range=0, bullet=""`) that must be ignored; (4) KR2 `hero_wizard` (`ray_wizard`) and KR3 `hero_phoenix` (`ray_phoenix`) have `bullet.damage_max == 0` and derive damage from `hero.level_stats.ranged_damage_min/max[lv]`.
  - **Cross-Gen Progression & Native Level-Up Signal** (`kr*/game_settings.lua`, `all/utils.lua` `U.get_hero_level` L1352–1366, `all/script_utils.lua` `SU.hero_level_up` L627–670): All 3 games define 9-tier `hero_xp_thresholds` (`max_lv = 10`). KR1 sets `hero_xp_ephemeral = true` (`stage_reset`), resetting heroes to Lv1 per stage and auto-unlocking skills via `sk.xp_level_steps` (Lv2/5/8 & Lv4/7/10); KR2/KR3 use `persistent` XP + `sk.hr_cost` (`max_lv = 3`). `SU.hero_level_up` increments `hero.level`, calls `hero.fn_level_up(e, store)`, and emits native signal `"hero-level-increased"` with the hero entity.
  - **Localized Descriptions (`all/i18n.lua` L34–61, `all-desktop/screen_map.lua` L88–151 & L5044–5074)**: Active strings table is `i18n.msgs[i18n.current_locale]` (with fallback `default_locale`/`"en"`). Hero prefix is `info.i18n_key or string.upper(template_name)`; skill key is `string.upper(sk.key or sk_name)`. Lookup `<PFX>_<SK>_DESCRIPTION_<lv>` yields 80/80 in KR2 and 85/85 playable-hero skills in KR3 (in both `en` and `zh-Hans`); KR3 `hero_catha` `skills.ultimate` uses 0-indexed `duration`/`range` tables (`[0]=1.5`, `[0]=160`) because KR3 `power_3` Hero Spells are castable at base rank 0. KR1 lacks per-skill description keys and instead provides `<PFX>_SPECIAL` alongside template/mod parameters (`mod_gerald_courage.courage`, `mod_denas_tower.{range_factor,cooldown_factor}`).
  - `all/script_utils.lua` routines `y_hero_walk_waypoints`, `soldier_idle`, `soldier_regen` and `y_soldier_do_ranged_attack` supply evidence for [hero activity](#hero-activity). Timed skills can update `ts` even on a failed target search.

### Tower cards and route evidence

- `inspect(target="tower")` requests `tower_details`. `act` uses `cards_only=True` for power purchase preflight. The shared `tower_cards.lua` follows menu options through templates, soldiers, projectiles, payloads and modifiers. `utils.predict_damage` L1147–1148 halves armor for explosion and electrical damage. KR3 burst arrows have a physical hit and magical payload. Rank clocks use the title's `game_scripts.lua`, including KR2 L3225–3235 and KR3 L292–300. Prefer structured `stats` when localization differs.
- `hires[].total_at_capacity` includes nominal repair and the full roster of that unit type. `hires[].price` is the replacement cost. Check `auto_replenish` and `paid_attacks`. `first_full_cooldown=false` still allows proc, summon or target conditions.
- In `vis.bans`, bit `0x01000000` means thorn, twister or raggify in KR1, KR2 or KR3 respectively. `script_utils.unit_dodges` L138 checks `dodge.ranged`.
- Normal fire originates at `pos + tower.range_offset`. KR2 mech fire originates at the deployed soldier (L2238). KR3 Bastion uses `default_rally_pos` (L1607, L1626) and Pixie uses `e.pos` (L18999). These exceptions use `fire_origin`. A KR3 rock thrower can use a +10 offset on a +12 holder. Hero offsets walk actual nodes and shorten under `NF_RALLY` and grid checks.
- `path_db.nodes_to_goal` L232–251 follows `path_end_node` and `path_connections`. KR3 L13 follows 1 → 4 → 5. ETA excludes portal jumps and accounts for tunnel transit when present (`all/scripts.lua` L4029–4103, L5462). See `tests/test_batch3b.py` for native levels, first-purchase coroutines, latch boundaries and payload baselines.

### Observation limits and attribution

- `bridge_core.lua` reports live `e.health` and `nav_path.pi`. Python marks stats as observed and moves varying values into `observed_ranges`. Each ID counts once under its first observed wave and path. `called_early` records a signal. Polls cannot prove spawn wave or capture every spawn. A partial window never replaces a closed one.
- `mechanics` records wave-zero locks, the first observed absence of a previously locked tower, map interactions and observed special tower prices. Cold cards supply repair, hire and paid attack details. No wave preview feeds these records.
- `diagnostics` references simulation ticks and, where relevant, event sequences and zero-based action or decision indices. The pre-loss window checks the last five prior actions within 5 s. First cooldown evidence requires settled rank 1, an explicit `first_full_cooldown` and elapsed time below the card's rank-one cooldown.
- Actual rallies use the same attack ellipses as candidates. XP stalls come from the bridge. Ready abilities and nondecreasing gold of at least 100 use the longest sampled combat window of at least 12 s, with gaps up to 1 s. Cast and spending receipts interrupt the corresponding windows. These observations establish timing and geometry only.

### Positioning evidence at a pause

- `tests/test_positioning.py` exercises `script_utils.can_range_soldier(store, enemy, unit)` in all three VMs. KR1's shadow archer has a 50–145 range and Alleria has a 45–150 basic ranged attack. Their firing distances come from the active attacks. The adapter checks actual soldiers individually before proposing a change for their whole squad.
- The KR1 test runs `y_enemy_range_attacks`, `create_bullet_damage` and `systems.health:on_update`. The arrow has a `target_id` and can lack a `source_id`. A recent attack timestamp (3 s), recent `regen.last_hit_ts` (2 s) and current target eligibility indicate exposure. They cannot prove who inflicted damage. These checks add no pause event.

### Enemy immunity evidence and visibility

- `all/utils.lua` L1328–1332 checks `vis.bans` for targeting. `all/systems.lua` L1035–1038 checks `health.immune_to` for damage. For an observed entity only, intersect each live mask with its own template mask before decoding names. Use bits shared across the template's `vis.bans_*` phases. A birth mask of `F_ALL` alone gives no evidence. KR2 Umbra pieces switch to `bans_walking` at `kr2/game_scripts.lua` L9123. KR2 Tremors switch below/above ground at L75/95. KR3 Bandersnatches switch rolling/standing at `kr3/game_scripts.lua` L9117/9157/9172.
- `all/scripts.lua` L5350–5406 sets `F_ALL` during teleport and also stuns the target. L5567 masks the outgoing polymorph target. KR1 thorns add one bit (`kr1/game_scripts.lua` L7527–7533). KR3 time lapse sets `F_ALL` (L14733–14764) and raggification changes one bit (L15277/15333). KR2 Blacksurge temporarily changes both masks (L1548–1549/1593–1594). The KR2 twister itself checks targeting at L3939 and switches death/clickability during pickup and release at L3956–3965/3987–3988.
- A ranged ban alone gives `ranged_untargetable`. KR2 Nightscale's hide mask and the active Xerxes invisibility modifier provide separate evidence for `stealth` (`kr2/game_scripts.lua` L951–972, L7545–7580). `tests/test_enemy_immunities.py` runs the native modifiers, phase changes and recovery. Real Bloodshell and Scourger Banshee masks are positive controls.

### Sunray and Neptune point orders

- KR1 `data/levels/level09_data.lua` L779–790 places Sunray at T71. `data/tower_menus_data.lua` L539–561 offers `upgrade_power(ray)` and `tw_point`. `game_templates.lua` L1569–1575, L1605–1614 and L6939–6947 define four 100-gold ranks, the attack and the true-damage ray with a disintegration flag. The menu level stays at 1. Ray cooldown is 19/16/13/10 s.
- `kr1/game_scripts.lua` L924–930 checks a living, ranged-targetable enemy. `all/utils.lua` L881–914 tests the offset click rectangle. L975–994 of the KR1 script selects again by coordinates with a broader filter. Only return centers that resolve to the same entity in both selections. A point is valid at observation time and can go stale as the simulation advances.
- KR1 L942–972 resets the clock when the rank changes. The prior `allowed` flag can persist during `ready_start`. KR1 L980–994 and `kr2/game_scripts.lua` L3631–3675 consume coordinates and reset the clock before clearing `allowed`. Both paths check pending coordinates and the native timer. Only Sunray requires the enemy callback and readiness animation. Neptune accepts ground points. See `tests/test_sunray.py` for native coroutine and animation checks.

## Native orders

Only numeric `active_slot_idx == 3` permits gameplay writes, including `set_paused`, `configure_auto_pause` and deferred restart. The session checks before `act` and `execute`. The shared Lua guard enforces the rule at execution time. Read queries remain available on all slots.

Only allowlisted semantic commands reach the native entrypoints below. `act` is sequential. Verify pending manual work before ordering again. A queued purchase with `settled=false` stops immediately under [strict receipt checks](#purchase-mechanics).

| Action | Native Entrypoint / Mutation | Verified Source |
| :--- | :--- | :--- |
| **Build / Upgrade / Unblock Tower** | Validate the live menu, locks and price, set `e.tower.upgrade_to` and emit `tower-built`. Native `tower_upgrade` creates the replacement and charges the player. A paid foundation unlock is excluded from `spent`. | `game_gui.lua` P#294 L5513 and `systems.lua` P#17 L767–812 |
| **Buy Tower Skill** | Check `e.powers[name]`, rank cap and funds. Charge `price_base` at rank zero or `price_inc` thereafter. Increment `p.level`, set `p.changed`, deduct the cost, add it to `e.tower.spent` and emit `tower-power-upgraded`. | `game_gui.lua` P#294 L5517–5556 |
| **Sell Tower** | Require both `e.tower.can_be_sold` and `tw_sell` in the current menu before quoting a refund or setting `e.tower.sell = true`. | `game_gui.lua` L5165–5213, L5560–5562 and `systems.lua` L713–765 |
| **Set Barracks Rally** | Validate `is_inside_ellipse` (`rally_range`) + `path_db:valid_node_nearby` / terrain; set `e.barrack.rally_pos = v(wx, wy)` and `e.barrack.rally_new = true`. | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_TOWER`) |
| **Move Hero** | Validate destination via `nav_grid` / `valid_terrains_dest` / `find_waypoints`; set `hero.nav_rally.pos`, `.center`, `.new = true`. Supports `(x, y)` or optional `near_tower="T#"` (resolves built barrack `rally_pos`, else `default_rally_pos`, else nearest legal walkable road node inside tower coverage, with `hero_id` support for clones). | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_HERO`) |
| **Cast Ability (1/2/3)** | [Automatic casts](#conditional-reinforcements) are restricted to power 2. Check readiness and target before `fire`. Only a real power 1 cast outside a valid path may call `level:fn_can_power(store, mode, point)`. KR3 L17 Malik can set `got_thunder` during validation. | `game_gui.lua` L5025–5031, KR1 L08/10/12 and KR3 `game_scripts.lua` L20060–20067 |
| **Call Next Wave Early** | Validate `store.next_wave_group_ready` & not `waves_finished`; set `store.send_next_wave = true`. | `game_gui.lua` P#153 L2429, P#310 L6135; `systems.lua` P#8 |
| **Click Tactical Entity (`click_entity`)** | Validate against strict tactical allowlist + `e.ui.can_click == true` (+ `tower.ui.click_proxies` membership for unblock modifiers); set `e.ui.clicked = true` and pulse 1–2 ticks per click (`clicks=1..10`) with early stop. Guarded retreat or reinforcement watches recheck risks during settlement. | `game_gui.lua` P#279 L5076–5086; `kr1/game_scripts.lua` P#136/150; `kr2/game_scripts.lua` P#151; `kr3/game_scripts.lua` P#299/490/493/504 |
| **Buy Special Tower Soldier (`tw_buy_soldier`)** | Check menu, capacity, gold and `unit_bought`. While the door opens, `settled=false` indicates a pending order. The native script charges gold and registers the unit before clearing `unit_bought`. | `game_gui.lua` P#289, `all/scripts.lua` L1883–1904 |
| **Buy Special Tower Attack (`tw_buy_attack`)** | KR2 camp charges 25/45/60 gold. Only `new_pos` stays pending, since `arg` survives. The KR3 dragon consumes `arg` and updates `ui.can_select` on the next tick. | `game_gui.lua` P#279/294, KR2 `game_scripts.lua` L4920–4932, KR3 L19297–19309 |
| **Fire Point Tower (`tw_point`)** | Validate the menu, unblocked state, `allowed`, empty `new_pos`, cooldown and native selection rules in the Sunray and Neptune section above. Write `user_selection.in_progress = false` and `user_selection.new_pos = v(wx, wy)`. | `game_gui.lua` P#279/301 |
| **Dismiss Notification (Single/Multi-Page)** | Clear `game_gui.notiview.show_next = nil` (prevents multi-page `TUTORIAL_1 -> TUTORIAL_2` re-open loop) and call `game_gui.notiview:hide()`. | `game_gui.lua` P#227–232 L4384–4484 |
| **Restart Level** | Reply with `deferred=true`, then call `game_gui:restart_game()`. Track the new battle even if `game_init` is skipped. Persistent hero XP can be saved to the active slot. | `game_gui.lua` P#85 L1412–1423, `game.lua` P#6 L187–208 |

Native saves are plain Lua tables (`klua.persistence`, `all/storage_io_generic.lua`). Keep AI data outside those tables. See [save isolation](AGENTS.md#3-save-isolation) and [save baselines](HANDOFF.md#save-baselines).
