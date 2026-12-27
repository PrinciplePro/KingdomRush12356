# HANDOFF.md — Kingdom Rush AI Tactical Companion (KR1 / KR2 / KR3)

## Status Summary
- **Supported Titles (All Verified Live on Disposable Slot 3)**:
  - **KR1 — Kingdom Rush** (Steam AppID `246420`, `kr1-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 2 abilities `power_1`/`power_2`, hero-free Stages 1–3).
  - **KR2 — Kingdom Rush Frontiers** (Steam AppID `458710`, `kr2-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 2 abilities `power_1`/`power_2`, single-hero).
  - **KR3 — Kingdom Rush Origins** (Steam AppID `816340`, `kr3-desktop-6.4.46`, LÖVE 0.10.2 / LuaJIT 2.0.4, 3 abilities `power_1`/`power_2`/`power_3`, single-hero).
- **Completion**: Phase 0–3, topology choke-point deduplication, native `dismiss_notification` popup recovery, shared `love2d_common` extraction, KR1/KR2 adapters, and **Batch 1 (in-battle perception, lead-projection fix, two-tier `auto_pause`, economy/range inspect, `game_id` isolation, overlay & post-battle upgrades)** are complete on branch `main`.
- **Test Baseline**: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` → **35/35 PASS** (real KR1/KR2/KR3 `lua51.dll` LuaJIT 2.0.4 VM + embedded `lib/json.lua` tests, Batch 1 skull-flag/enemy-status/soldiers/`can_rally`/two-tier `auto_pause`/lead-projection/overlay/isolation tests, launch wrapper CLI tests, MCP stdio subprocess tests).

### Milestone Commits (`main`)
- `d33accf` — `docs: add Phase 0 recon for KR3 Origins`
- `0394834` — `feat(phase1a): add KR3 read-only NDJSON bridge, pause/auto-pause, and launch wrapper`
- `5ff24c5` — `feat(phase1b): add 9 native KR3 write actions, 2-tick paused settlement, and deferred restart`
- `df40e87` — `feat(phase2): freeze KR3 event_log/auto-pause and add topology, blackbox, notes, advisor, and 2D visualizer`
- `4f8e414` — `feat(phase3): add 4-tool MCP server, session watchdog/auto-attribution, and live smoke`
- `ecfe54c` — `fix(topology): deduplicate overlapping road segments for choke point ranking`
- `9d03ac5` — `docs: add HANDOFF.md for session handoff`
- `37e3310` — `refactor(adapters): extract love2d_common core, add KR1/KR2 adapters & dismiss_notification`
- *(Current Batch 1 changes)* — Human-fair skull-flag `next_wave` preview, enemy control/immunity + 0-lead fix, barrack `soldiers` & `can_rally` gating, two-tier `leak_danger` + 4 edge-triggered `auto_pause` events, `refund_gold` + `upgrade_analysis`, `<data-dir>/<game_id>/` isolation, `observed_waves`/`towers_at_leak`, merged overlay spawn/path labels (35/35 PASS).

## Architecture
- **Shared Love2D Bridge Core** ([bridge_core.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/love2d_common/bridge_core.lua), `0.4.0-batch1`): Non-blocking TCP NDJSON server on `127.0.0.1:18770`, Slot 1 hard write-guard (`SLOT_1_PROTECTED` / `NO_ACTIVE_SLOT`), 256-entry ring buffer `event_log`, idempotent `hump.signal` hooks, **11 auto-pause triggers** (`wave_start`, `new_enemy_type`, two-tier warning/critical+ETA `leak_danger` with teleport re-arm, `max_run_seconds`, `gold_threshold`, `hero_low_hp`, `hero_died`, plus edge-triggered `life_lost`, `next_wave_ready`, `path_activated`, `build_complete`), human-fair `battle.next_wave` skull-flag preview (`store.seen` unseen `"?"` mask, Iron count hiding, countdown & early-call gold), enemy `effective_speed` (0 when `blocked`/`stunned`, raw slowed `motion.max_speed` with zero double-slow) & sparse tags (`is_boss`/`is_miniboss`/`ranged`/`stealth`/`immune_to`), barrack aggregated `soldiers` + corrected `can_rally` (`sorcerer`/`necromancer`/`frankenstein`/`druid` summon-power gated; `mecha` immediately rallyable; merc camps `#soldiers > 0`), `refund_gold` (Wave 0 full vs mid-wave `refund_factor`), upgrade option `range`/`rally_range`, native write actions with 2-tick paused settlement, `dismiss_notification` (`notiview:hide()`), `store.level.locked_towers` fairness lock, and deferred `restart_level` keeping the TCP socket alive.
- **Thin Game Adapters** (all support `LUA_PATH` `require("bridge_core")` + `debug.getinfo` relative `dofile` fallback):
  - [adapters/kr1/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr1/kr_ai_bridge.lua) (`kr1`, 2 abilities) via [launch_kr1.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr1.cmd)
  - [adapters/kr2/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr2/kr_ai_bridge.lua) (`kr2`, 2 abilities) via [launch_kr2.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr2.cmd)
  - [adapters/kr3/kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr3/kr_ai_bridge.lua) (`kr3`, 3 abilities) via [launch_kr3.cmd](file:///d:/My%20Coding/KingdomRush12356/scripts/launch_kr3.cmd)
- **Tactics Layer** (`tactics/`): Loopback client (`bridge_client.py`), spatially deduplicated choke-point geometry + 0-lead blocked/stunned `project_enemy_lead_pos` + multi-tier `analyze_tower_upgrade_ranges` (`topology.py`), hard-fact post-battle attribution with `towers_at_leak` & live `observed_waves` (`blackbox.py`), dimension-isolated stage notes merging `observed_waves` (`notes.py`), compact hot/cold tactical digest (`advisor.py`), and Pillow 2D tactical overlay renderer <=1024px with merged co-located spawn pills (`S2/S3/S5/S6`), mid-path `P#` badges, and `!S#` incoming-wave highlights (`visualizer.py`).
- **4-Tool MCP Server** (`mcp_bridge/`): Single shared MCP server (`mcp==2.4.1`, `MCPServer`) serving KR1/KR2/KR3 over `127.0.0.1:18770`, exposing strictly 4 gameplay semantic tools: `observe`, `inspect`, `act`, `execute`.
  - Per-`game_id` sandbox isolation: `--data-dir` automatically resolves to `<data-dir>/<game_id>/{runs,notes,latest_overlay.png}` (e.g., `kr1/`, `kr2/`, `kr3/`) so KR1/KR2/KR3 never overwrite each other.
  - `observe(include_map=True)` and `execute(..., include_map=True)` return native `ImageContent` (`image/png`) and save `<data-dir>/<game_id>/latest_overlay.png` (zero Base64 in JSON text).
  - `inspect(target="tower")` exposes cold `upgrade_analysis` (unaffordable prices, gold shortfall, multi-tier range coverage deltas & newly reached paths) without bloating `observe()`.
  - `execute()` supports `pause_on` over all 8 event flags (default: `wave_start`, `new_enemy_type`, `leak_danger`, `hero_died`, `life_lost`, `path_activated`; opt-in: `next_wave_ready`, `build_complete`) plus `leak_danger_nodes` / `leak_critical_nodes` / `leak_critical_eta`, guards against open popups (`NOTIFICATION_OPEN`), enforces host wall-clock watchdog, and auto-saves blackbox + notes on `game_outcome`.

## MCP Configuration
- **Registered**: `kingdom-rush-tactics` is merged into `C:\Users\Admin\.gemini\config\mcp_config.json` (preserving all 5 pre-existing servers).
- **Runtime**: `D:/My Coding/KingdomRush12356/.venv/Scripts/python.exe -m mcp_bridge.server --data-dir D:/My Coding/AI-GamePlay-Sandbox/KRPlay` with `PYTHONPATH=D:/My Coding/KingdomRush12356`.

## Safety Guardrails & Save Baselines
- **Steam Game Dirs Strictly Read-Only**: Never modify, unpack into, or drop files in KR1/KR2/KR3 Steam install directories. Rollback = clear Steam Launch Options.
- **Save File Isolation (`active_slot_idx == 1` blocked with `SLOT_1_PROTECTED`)**:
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
   - Rare stage-specific special buildings (`tw_buy_soldier` / `tw_buy_attack` / `tw_point`, e.g. KR1 Elves / KR2 Pirates) are safely ignored during serialization without errors; standard 4 towers + specializations + blocked holder unblocking (`tw_unblock`) are supported.
