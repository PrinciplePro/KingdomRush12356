# HANDOFF.md — Kingdom Rush AI Tactical Companion (KR3 Origins)

## Status Summary
- **Starter Title**: **KR3 — Kingdom Rush Origins** (Steam AppID `816340`, `kr3-desktop-6.4.46`, single-hero LÖVE 0.10.2 / LuaJIT 2.0.4).
- **Completion**: Phase 0–3 plus topology choke-point deduplication fix are complete on branch `main` and verified live on disposable **Slot 3**.
- **Test Baseline**: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` → **23/23 PASS** (includes real KR3 `lua51.dll` LuaJIT 2.0.4 VM tests, MCP stdio subprocess tests, and topology dedup/ranking tests).

### Milestone Commits (`main`)
- `d33accf` — `docs: add Phase 0 recon for KR3 Origins`
- `0394834` — `feat(phase1a): add KR3 read-only NDJSON bridge, pause/auto-pause, and launch wrapper`
- `5ff24c5` — `feat(phase1b): add 9 native KR3 write actions, 2-tick paused settlement, and deferred restart`
- `df40e87` — `feat(phase2): freeze KR3 event_log/auto-pause and add topology, blackbox, notes, advisor, and 2D visualizer`
- `4f8e414` — `feat(phase3): add 4-tool MCP server, session watchdog/auto-attribution, and live smoke`
- `ecfe54c` — `fix(topology): deduplicate overlapping road segments for choke point ranking`

## Architecture
- **Game Adapter** ([kr_ai_bridge.lua](file:///d:/My%20Coding/KingdomRush12356/adapters/kr3/kr_ai_bridge.lua), `0.3.0-phase2`): Read-only mounted via `scripts/launch_kr3.cmd` (Steam Launch Options), listens on `127.0.0.1:18770` (NDJSON), includes 256-entry ring buffer `event_log`, idempotent `hump.signal` hooks, 7 auto-pause triggers (`wave_start`, `new_enemy_type`, `leak_danger`, `max_run_seconds`, `gold_threshold`, `hero_low_hp`, `hero_died`), 9 native write commands with 2-tick paused settlement, and deferred `restart_level` keeping the TCP socket alive.
- **Tactics Layer** (`tactics/`): Loopback client (`bridge_client.py`), spatially deduplicated choke-point & enemy lead-cluster geometry (`topology.py`), hard-fact post-battle attribution (`blackbox.py`), dimension-isolated stage notes (`notes.py`), low-token tactical digest (`advisor.py`), and Pillow 2D tactical overlay renderer <=1024px (`visualizer.py`).
- **4-Tool MCP Server** (`mcp_bridge/`): Built on `mcp==2.4.1` (`MCPServer`), exposing strictly 4 gameplay semantic tools: `observe`, `inspect`, `act`, `execute`.
  - `observe(include_map=True)` and `execute(..., include_map=True)` return native `ImageContent` (`image/png`) and save `<data-dir>/latest_overlay.png` (zero Base64 in JSON text).
  - `execute()` enforces host wall-clock watchdog `max(15.0, max_seconds * 2.0 + 10.0)` and auto-saves blackbox + dimension-isolated notes on `game_outcome`.

## MCP Configuration
- **Registered**: `kingdom-rush-tactics` is merged into `C:\Users\Admin\.gemini\config\mcp_config.json` (preserving all 5 pre-existing servers).
- **Runtime**: `D:/My Coding/KingdomRush12356/.venv/Scripts/python.exe -m mcp_bridge.server --data-dir D:/My Coding/AI-GamePlay-Sandbox/KRPlay` with `PYTHONPATH=D:/My Coding/KingdomRush12356`.
- **Sandbox State**: Smoke artifacts (`kr3_L02_m1_d3*.json`) were removed from `D:\My Coding\AI-GamePlay-Sandbox\KRPlay\runs\` and `notes\`; directories remain clean for real play.

## Safety Guardrails
- **Steam Game Dir Read-Only**: Never modify, unpack into, or drop files in `d:\SteamLibrary\steamapps\common\Kingdom Rush Origins`. Rollback = clear Steam Launch Options.
- **Save File Isolation**: Main progress `%APPDATA%\kingdom_rush_origins\slot_1.lua` is protected (`active_slot_idx == 1` blocked with `SLOT_1_PROTECTED`). Baseline SHA256: `0970D9B6B666A1D95B0A17EC84168544F4183D72B9EE0C853168DB024B12E5D3`. Pre-Phase-1B backup: `d:\My Coding\KingdomRush12356\backups\pre_phase1b_20261226_172538` (gitignored).
- **No `run_lua` / No Save Pollution**: Strictly 4 gameplay semantic tools; all runs/notes live outside game saves under `--data-dir`.
- **Python Environment**: Always use `.\.venv\Scripts\python.exe` (never bare `python`).

## Quick Start (Next Gameplay Session)
1. Launch **Kingdom Rush Origins** from Steam (keep `"D:\My Coding\KingdomRush12356\scripts\launch_kr3.cmd" %command%` in Launch Options).
2. Enter disposable **Slot 3** and start a stage (avoid Slot 1).
3. In a fresh AI session with `kingdom-rush-tactics` MCP loaded:
   - Call `observe(include_map=True)` to inspect layout, gold, heroes, abilities, and deduplicated `choke_slots`.
   - Call `act(orders=[...])` while paused to build/upgrade/sell towers, set rally points, move hero, cast abilities, or restart (with optional `adjustments` for stage notes).
   - Call `execute(max_seconds=..., pause_on=[...])` to advance simulation time and automatically receive the next digest, events, and end-of-battle attribution.
4. **Known KR3 Gameplay Quirk**: Even on Stage 2+, abilities (`power_1`/`power_2`/`power_3`) report `ABILITY_LOCKED` during Wave 0 before the first wave starts; they unlock once Wave 1 begins.
