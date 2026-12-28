# HANDOFF.md — Kingdom Rush AI Tactical Companion (KR1 / KR2 / KR3)

## Status Summary
- **Supported Titles (All Verified Live on Disposable Slot 3)**:
  - **KR1 — Kingdom Rush** (Steam AppID `246420`, `kr1-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 2 abilities `power_1`/`power_2`, hero-free Stages 1–3).
  - **KR2 — Kingdom Rush Frontiers** (Steam AppID `458710`, `kr2-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 2 abilities `power_1`/`power_2`, single-hero).
  - **KR3 — Kingdom Rush Origins** (Steam AppID `816340`, `kr3-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 3 abilities `power_1`/`power_2`/`power_3`, single-hero).
- **Completion**: Phase 0–3, topology choke-point deduplication, native `dismiss_notification` popup recovery, shared `love2d_common` extraction, KR1/KR2 adapters, **Batch 1** (in-battle perception, lead-projection fix, two-tier `auto_pause`, economy/range inspect, `game_id` isolation, overlay & post-battle upgrades), **Batch 2** (KR1–3 Boss tower block/destroy telemetry + auto-pause, generic tactical `click_entity`, `tw_buy_soldier`/`tw_buy_attack`/`tw_point` special tower actions, Durax clone & hero revive/skills, special modes, cutscene `gui_hidden` & multi-page `notiview` guards), **Patch 2.5** (read-only challenge rules, clamped/raw star upgrades across KR1/KR2/KR3 real keys, compact hero skill `lv` & readable `mode` in `observe()`, and cold `inspect(target="loadout")` dossier), and **Patch 2.6** (cross-gen data-driven self-describing hero cards with localized skill descriptions & effective params, hero micro-state `lv`/`xp_pct`/`state`/`idle_sec`/`near_tower` + conditional `hero_idle_hint`, `move_hero(near_tower="T#")`, single-shot `hero_ready` & idempotent `hero_level_up` events, and `notes.py` `loadout_sig` decoupling) are complete on branch `main`.
- **Batch 3A** adds Slot 3 enforcement, native special-action fixes, bounded event delivery and compact run evidence. Verification was offline only.
- **Test baseline** — `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` → **129/129 PASS**. Includes all three native `lua51.dll` VMs, embedded game templates, scripts, levels and menus, loopback protocol tests and the four-tool MCP CLI.

### Milestone Commits (`main`)
- `d33accf` — `docs: add Phase 0 recon for KR3 Origins`
- `0394834` — `feat(phase1a): add KR3 read-only NDJSON bridge, pause/auto-pause, and launch wrapper`
- `5ff24c5` — `feat(phase1b): add 9 native KR3 write actions, 2-tick paused settlement, and deferred restart`
- `df40e87` — `feat(phase2): freeze KR3 event_log/auto-pause and add topology, blackbox, notes, advisor, and 2D visualizer`
- `4f8e414` — `feat(phase3): add 4-tool MCP server, session watchdog/auto-attribution, and live smoke`
- `ecfe54c` — `fix(topology): deduplicate overlapping road segments for choke point ranking`
- `9d03ac5` — `docs: add HANDOFF.md for session handoff`
- `37e3310` — `refactor(adapters): extract love2d_common core, add KR1/KR2 adapters & dismiss_notification`
- *(Batch 1)* — Human-fair skull-flag `next_wave` preview, enemy control/immunity + 0-lead fix, barrack `soldiers` & `can_rally` gating, two-tier `leak_danger` + 4 edge-triggered `auto_pause` events, `refund_gold` + `upgrade_analysis`, `<data-dir>/<game_id>/` isolation, `observed_waves`/`towers_at_leak`, merged overlay spawn/path labels.
- *(Current Batch 2 changes)* — Boss tower blocking (`block_info` + edge anti-spam `tower_blocked`) & destruction (`tower-removed` `destroy=true` -> `tower_destroyed`), generic tactical `click_entity` (early-stopping multi-click + `holder_id` shortcut + strict allowlist), trilogy special tower actions (`buy_tower_soldier`, `buy_tower_attack`, `point_tower`), hero `revive_remaining_sec`/skills + KR3 `hero_durax_clone` union & independent movement, special mode `max_upgrade_level`/`locked_towers`/`hero_enabled`, cutscene `gui_hidden` & multi-page `notiview.show_next` guards (41/41 PASS).
- *(Current Patch 2.5 changes)* — Pure read-only challenge rules & meta-progression perception: Lua `battle.{mode_name, lives_max, upgrades, tower_families}` + ability `upgrade_class/upgrade_level/upgrade_raw_level` (KR1/KR2 `engineers`/`rain`, KR3 `rocks`/`thunder`; strict `cap==nil` vs `cap==0` clamping), minimal hot `observe()` additions (`battle.mode` readable name + `heroes[].skills[].lv`), and cold `inspect(target="loadout")` opening dossier (46/46 PASS).
- *(Current Patch 2.6 changes)* — Cross-gen self-describing hero cards (`combat_profile`, `progression` `stage_reset` vs `persistent`, localized i18n `skills[]` with effective params & KR1 `unlock_lv` / KR2–3 strict `lv=0` stripping), compact hot hero micro-state (`lv`/`xp_pct`/`state`/`idle_sec`/`near_tower` + conditional `hero_idle_hint`, +0B hero-free / +37–51B single-hero engaged), `move_hero(near_tower="T#")` with walkable terrain validation & clone `hero_id` support, single-shot `hero_ready` (`<0.45 -> >=0.85`, default `pause_on`) & idempotent `hero_level_up` (`hero-level-increased` signal + `skill_changes`), and `notes.py` `loadout_sig` decoupling (immune to in-stage level-ups, 100% legacy-note compatible, emits `loadout_changed` on hero/skill/star-upgrade diffs) (51/51 PASS).

## Architecture
- **Shared Love2D Bridge Core** ([bridge_core.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/love2d_common/bridge_core.lua), `0.8.0-batch3b`): Non-blocking TCP NDJSON server on `127.0.0.1:18770`, unified `assert_write_allowed()` safety gate (`SLOT_3_REQUIRED` / `SLOT_1_PROTECTED` / `NO_ACTIVE_SLOT` / `NOT_IN_BATTLE` / `PAUSE_MENU_OPEN` / `GUI_HIDDEN`), 4096-entry `event_log` with 256 recent rows for replay, idempotent `hump.signal` hooks (with `sig.remove` cleanup, including `"tower-removed"` filtered strictly on `destroy == true and sell ~= true` and `"hero-level-increased"` with `skill_changes` diffing), **15 auto-pause triggers** (`wave_start`, `new_enemy_type`, two-tier warning/critical+ETA `leak_danger` with teleport re-arm, `max_run_seconds`, `gold_threshold`, `hero_low_hp`, clone-safe `hero_died`, single-shot `<0.45 -> >=0.85` `hero_ready`, opt-in `hero_level_up`, `life_lost`, edge anti-spam `tower_blocked`, `tower_destroyed`, `next_wave_ready`, `path_activated`, `build_complete`), human-fair `battle.next_wave` skull-flag preview, `battle.{mode_name, lives_max, max_upgrade_level, locked_towers, hero_enabled, upgrades, tower_families}`, top-level `gui_hidden` & sparse `interactables`, enemy `effective_speed` & sparse tags, barrack `soldiers` + `can_rally`, built-tower `block_info` & `special_options` (omitted when empty), `refund_gold`, unioned `heroes` (including KR3 `hero_durax_clone`, `revive_remaining_sec`, `combat_profile`, `progression`, real-time `state`/`idle_sec`, and localized `skills` with effective params), abilities with `upgrade_class`/`upgrade_level`/`upgrade_raw_level`, native write actions including `move_hero` (`x,y` or `near_tower="T#"` with walkable `grid_db`/`path_db` check), `click_entity` (with micro-step auto-pause shielding & early stop), `buy_tower_soldier`, `buy_tower_attack`, `point_tower`, multi-page-safe `dismiss_notification` (`notiview.show_next = nil`), and deferred `restart_level`.
- **Thin Game Adapters** (all support `LUA_PATH` `require("bridge_core")` + `debug.getinfo` relative `dofile` fallback):
  - [adapters/kr1/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr1/kr_ai_bridge.lua) (`kr1`, 2 abilities) via [launch_kr1.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr1.cmd)
  - [adapters/kr2/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr2/kr_ai_bridge.lua) (`kr2`, 2 abilities) via [launch_kr2.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr2.cmd)
  - [adapters/kr3/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr3/kr_ai_bridge.lua) (`kr3`, 3 abilities) via [launch_kr3.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr3.cmd)
- **Tactics Layer** (`tactics/`): Loopback client (`bridge_client.py`, including `click_entity` / `buy_tower_soldier` / `buy_tower_attack` / `point_tower`), spatially deduplicated choke-point geometry + 0-lead blocked/stunned `project_enemy_lead_pos` + multi-tier `analyze_tower_upgrade_ranges` (`topology.py`), hard-fact post-battle attribution with `towers_at_leak`, `tower_blocks`, `tower_destructions`, & live `observed_waves` (`blackbox.py`), dimension-isolated stage notes merging `observed_waves` (`notes.py`), compact hot/cold tactical digest omitting all empty Batch 2 keys on normal stages (`advisor.py`), and Pillow 2D tactical overlay renderer <=1024px (`visualizer.py`).
- **4-Tool MCP Server** (`mcp_bridge/`): Single shared MCP server (`mcp==2.4.1`, `MCPServer`) serving KR1/KR2/KR3 over `127.0.0.1:18770`, exposing strictly 4 gameplay semantic tools: `observe`, `inspect`, `act`, `execute`.
  - Per-`game_id` sandbox isolation: `--data-dir` automatically resolves to `<data-dir>/<game_dir>/{runs,notes,latest_overlay.png}` (`KR1/`, `KR2 Frontiers/`, `KR3 Origins/`) so KR1/KR2/KR3 never overwrite each other.
  - `observe(include_map=True)` and `execute(..., include_map=True)` return native `ImageContent` (`image/png`) and save `<data-dir>/<game_id>/latest_overlay.png` (zero Base64 in JSON text).
  - `inspect(target="tower")` exposes cold `upgrade_analysis` (unaffordable prices, gold shortfall, multi-tier range coverage deltas & newly reached paths) without bloating `observe()`; `inspect(target="loadout")` returns the one-shot static opening dossier (challenge rules, `lives_max`, allowed/disabled tower families, effective/raw star upgrades with cap diffs, self-describing hero cards with `combat_profile`/`progression`/localized `skills[]` & effective params, and ability upgrade levels); `inspect(target="notes")` automatically compares current `loadout_sig` against `last_loadout` and emits `loadout_changed` on hero/skill/upgrade changes while remaining 100% compatible with legacy note files.
  - `act(orders)` converges all native gameplay commands (including `move_hero(near_tower="T#")`, `click_entity`, `buy_tower_soldier`, `buy_tower_attack`, `point_tower`) under a strict allowlist with fail-fast execution.
  - `execute()` supports `pause_on` over all 12 event flags (default: `wave_start`, `new_enemy_type`, `leak_danger`, `hero_died`, `hero_ready`, `life_lost`, `tower_blocked`, `tower_destroyed`, `path_activated`; opt-in: `hero_level_up`, `next_wave_ready`, `build_complete`) plus `leak_danger_nodes` / `leak_critical_nodes` / `leak_critical_eta`, detects cutscene end (`cutscene_ended`) when started during `gui_hidden`, guards against open popups (`NOTIFICATION_OPEN`), enforces host wall-clock watchdog, and auto-saves blackbox + notes on `game_outcome`.

### Python consolidation (refactor Batch 3)
- Behaviour is unchanged. `summarize_state`, `build_loadout_report`, `BlackboxRecorder.analyze` and `TacticalSession.execute` are split into small private functions in the same files. Tool text, saved runs and notes match the previous version byte for byte.
- `tactics/common.py` holds the shared rules: `tower_slot` (never cast a slot ID, real ones include `"09"`), `HEAVY_ARMOR` (0.4) and `pick`. Road coverage has one implementation, `topology._walk_covered_road`.
- To add an auto-pause event, edit `PAUSE_EVENTS` in `session.py`, the signature and settings of `KRBridgeClient.configure_auto_pause`, the Lua switches and the `execute` tool text. `tests/test_contracts.py` fails until all of them agree.
- The Lua core split (Batch 4) is deferred.

### Test foundation (refactor Batch 2)
- `tests/support/` has the LuaJIT runner, bridge mocks, snapshots and a write guard that rejects any write outside the system temporary directory from the test process.
- `tests/snapshots/` pins the MCP tool definitions, the Lua replies and error texts of all three games, and the exact text of `observe`, `inspect`, `act` and `execute` over a scripted battle. Tests never update them. See `tests/support/snapshots.py` for how to accept an intended change. The Lua ones depend on the installed 6.4.46 builds.
- `tests/fixtures/legacy/` has copies of real KR1 L04 and L05 notes and runs from before schema 2.

### Failure paths (refactor Batch 1)
- A run left without a result is saved as `outcome: "in_progress"` when the battle changes, the game stops answering or the session closes. It never touches the stage note. Reconnecting to the same battle updates the same file. A run with no order, no advance and no in-wave event is not saved. A settled run is not saved again. Killing the MCP process outright still loses unsaved data.
- `restart_level` through `act` keeps its earlier meaning: it closes the attempt and counts it in the note.
- An unusable stage note is never overwritten. `observe` and `execute` continue with `note_error` (`code`, `message`, `path`) and no `stage_notes`. `inspect(target="notes")` returns `NOTE_CORRUPTED`. Settlement saves the run and returns `attempt_id: null` with the same error and any `unsaved_adjustments`. That attempt is not added after a later repair. Healthy output is unchanged.
- `bridge_core.lua` loads sibling modules by location when only the `dofile` fallback found it. Restart the game to load this change.
- A client timeout closes the socket, so a late reply cannot answer the next request.
- Live smoke scripts check state fields instead of version prefixes. `smoke_phase3.py` writes to a new temporary directory by default.

### Batch 3C stage memory and diagnostics
- Python only, with the existing Batch 3B bridge. Notes keep the `krX_L##_m#_d#.json` path. Schema 2 shares observed enemies, one representative `observed_waves[wave].by_path` sample per wave, and `mechanics`. Loading an older file groups unassignable aggregates under `legacy` in memory without rewriting the file.
- `attempts_count` and `best_stars` are lifetime values. The last 20 attempts retain compact leak summaries, positioning, diagnostics and adjustments. `inspect(target="notes")` filters history and rebuilds `leak_facts` for the current signature. `other_loadouts` summarizes the rest. Post-outcome adjustments target the original `attempt_id`.
- KR1 ignores temporary levels and skills. KR2/3 freeze the main hero's opening or delayed deployment level and skill ranks. An unknown opening level on a mid-game attachment suppresses experience reuse. Only effective star upgrades count.
- Review `inspect(target="blackbox")` or terminal attribution for observed `diagnostics`, even at three stars. See `CONTEXT_MAP.md` §3E for evidence limits. Offline L02 campaign Wave 0 UTF-8 text remained **5312 / 9624 / 8025 B** for KR1/2/3. No live play or save access.

### Batch 3B tactical queries and pauses
- Deploy `love2d_common/tower_cards.lua` alongside `bridge_core.lua` and the Python session. For a `special_holder`, use `inspect(target="tower", holder_id="T#")`. Read `card` on the current tower or a legal option. `hires[].total_at_capacity` includes nominal repair and a full roster of that unit type, even after repair. Use `hires[].price` for a replacement. Check `auto_replenish`, `paid_attacks`, and `powers`. Use structured `stats` for numbers where localization differs. `first_full_cooldown=false` can still require a proc, summon, or valid target.
- `inspect(target="enemies")` retains observed types across polls until the current run ends. `dodge.scope=melee_only` excludes arrows. No wave peek is needed. `xp_stalled_sec` appears after 12 continuous combat seconds without XP on a living, levelable hero.
- Check rally `covered_by` and `exit_fallback`. For `move_hero` with `near_tower`, use `offset="front"` toward incoming enemies or `"back"` toward the exit, optionally specifying `path_index` and `hero_id`. Omit the offset or use `"center"` for previous behavior. Check the returned position after terrain fallback.
- Repeating a threshold preserves its latch until gold falls below it or HP recovers by 10 percentage points above the threshold (capped at full). Leak alerts merge by path and severity. Control, clearance and retreat release suppression. ETA estimates remaining travel at current speed.
- Offline L02 campaign Wave 0, no notes or overlay, UTF-8 MCP text before → after for KR1 / KR2 / KR3 was 5312 → 5312 / 9624 → 9624 / 8025 → 8025 B. Reproduce with `tests.test_batch3b.Batch3B.test_observe_bytes_l02_campaign`. No live game or save access.

### Batch 3A run evidence
- Deploy the shared Lua core and Python session together. Event pages are scoped by `event_epoch`. Only normal synchronization acknowledges received sequences. Nonzero `dropped_events` marks loss of unconfirmed events after ring overflow.
- Run JSON keeps `actions`, `events` and `analysis`. Each stop in `decisions` references `execute_configs` by zero-based `config`. Use `event_seqs` for the same tick and `analysis.leak_events[].before_loss` for recent decision, warning and action indices. Warnings index `decisions`. Concurrent matches leave pause priority and leak latches unchanged.
- Actions include per-command time and gold receipts. A purchase with `settled=false` is pending. Let simulation advance and check the tower before ordering again. A missing receipt leaves settlement unknown and the session avoids retrying the write.
- A manual exit, level switch or lost connection during `execute` leaves an in-progress run with `snapshot_unavailable` and no outcome note.

## MCP Configuration
- **Registered**: `kingdom-rush-tactics` is merged into `C:\Users\Admin\.gemini\config\mcp_config.json` (preserving all 5 pre-existing servers).
- **Runtime**: `D:/My Coding/KingdomRush12356/.venv/Scripts/python.exe -m mcp_bridge.server --data-dir D:/My Coding/AI-GamePlay-Sandbox/KingdomRushPlay` with `PYTHONPATH=D:/My Coding/KingdomRush12356`.

## Safety Guardrails & Save Baselines
- **Steam Game Dirs Strictly Read-Only**: Never modify, unpack into, or drop files in KR1/KR2/KR3 Steam install directories. Rollback = clear Steam Launch Options.
- **Save file isolation** — `act`, `execute`, automatic pauses and all native writes require numeric Slot 3. Other slots retain read access. Historical Slot 1 baselines follow.
  - **KR1** `%APPDATA%\kingdom_rush\slot_1.lua` SHA256: `75F4FE87946FD3450E8CF75410AFFA77D6752F0DB2654C2EB1CCB681BFABB0C8`
  - **KR2** `%APPDATA%\kingdom_rush_frontiers\slot_1.lua` SHA256: `76C8324B38A31E3DBBCE852586FF4E30E5CFFB107E431D915EA1883ED15DE950`
  - **KR3** `%APPDATA%\kingdom_rush_origins\slot_1.lua` SHA256: `0970D9B6B666A1D95B0A17EC84168544F4183D72B9EE0C853168DB024B12E5D3`
  - Local backups (gitignored): `backups\pre_phase1b_20261226_172538` (KR3) and `backups\pre_kr1_kr2_20261226_201332` (KR1 & KR2).
- **No `run_lua` / No Save Pollution**: Strictly 4 gameplay semantic tools; all runs/notes live outside game saves under `--data-dir`.
- **Python Environment**: Always use `.\.venv\Scripts\python.exe` (never bare `python`).

## Quick Start (Next Gameplay Session — KR1 / KR2 / KR3)
1. Set Steam Launch Options for the title you want to play (launch **one** KR game at a time since all three share `127.0.0.1:18770`):
   - KR1: `"D:\My Coding\KingdomRush12356\scripts\launch_kr1.cmd" %command%`
   - KR2: `"D:\My Coding\KingdomRush12356\scripts\launch_kr2.cmd" %command%`
   - KR3: `"D:\My Coding\KingdomRush12356\scripts\launch_kr3.cmd" %command%`
2. Launch the game from Steam, enter disposable **Slot 3** (never Slot 1), and start a stage.
3. In a fresh AI session with `kingdom-rush-tactics` MCP loaded:
   - Call `observe(include_map=True)` to inspect layout, gold, heroes (`[]` on KR1 Stages 1–3 / KR2 L1 W0–W3), abilities (2 in KR1/KR2, 3 in KR3), `notification_open`, and deduplicated `choke_slots`.
   - Call `act(orders=[...])` while paused to dismiss popups (`dismiss_notification`), build/upgrade/sell towers, set rally points, move hero, cast abilities, or restart.
   - Call `execute(max_seconds=..., pause_on=[...])` to advance simulation time and automatically receive the next digest, events, and end-of-battle attribution.
4. **Known Gameplay Quirks**:
   - Even on Stage 2+, abilities report `ABILITY_LOCKED` during Wave 0 before Wave 1 starts; they unlock once Wave 1 begins.
   - KR1 Hero Room unlocks starting Stage 4 (`hero_gerald`), and hero XP is ephemeral (`hero_xp_ephemeral = true`, reset per stage); KR2 Stage 1 deploys `hero_alric` at Wave 4 after dismissing `TIP_HEROES`.
   - Stage-specific special buildings (`tw_buy_soldier` for KR1 Elves/Sasquash, KR2 Mercenaries, KR3 Ewoks; `tw_buy_attack` for KR2 Pirate Camp, KR3 Baby Black Dragon; `tw_point` for KR1 Sunray, KR2 Neptune) are exposed via compact `special_actions` and executed via `act()` (`buy_tower_soldier`, `buy_tower_attack`, `point_tower`); KR1 click-unblock modifiers (`mod_jt_tower`, `mod_veznan_tower`) and tactical map mechanics (`enemy_mactans`, KR3 plants/`crystal_arcane`, KR2 `button_steal_dragon_gold`) are exposed via `interactables` and triggered via `click_entity`.
