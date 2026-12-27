# AGENTS.md — Kingdom Rush AI Project Guardrails

## 1. Project Scope & Clean Seams (YAGNI)
- Goal: Universal AI tactical companion for Kingdom Rush series (4-tool MCP: `observe`, `inspect`, `act`, `execute`).
- **YAGNI**: Supported titles are **KR1** (`246420`), **KR2 Frontiers** (`458710`) and **KR3 Origins** (`816340`), all on `adapters/love2d_common/`. Do NOT build speculative abstractions or adapters for KR4/KR5 without explicit user approval.
- **3 Zero-Cost Seams (mandatory in every design & PR)**:
  1. **Decoupled Layers**: Keep game-specific Lua/C++ glue under `adapters/<game_id>/` and shared Python logic under `tactics/` and `mcp_bridge/`. Communicate exclusively over `127.0.0.1:18770` loopback JSON (NDJSON).
  2. **Data-Driven Cross-Gen Schema**:
     - Represent heroes as `heroes: [...]` array (never a single `hero` object).
     - Report legal `build_options` / `upgrade_options` / `power_options` dynamically from the game's runtime tables (`tower_menus_data` + `locked_towers`); never hardcode tower enums.
     - Unify spells, reinforcements, and hero ultimates under `abilities: [...]`.
  3. **Strict Semantic Boundary**: Expose ONLY gameplay semantic operations in MCP (`observe`, `inspect`, `act`, `execute`). **NEVER** expose arbitrary `run_lua`, shell exec, or raw memory/gold/HP mutation to gameplay MCP.
- **Experience Mode**: Default to human-style blind exploration + post-battle blackbox attribution + per-level notes + one-click retry; keep explicit wave-table peek behind an opt-in switch (`allow_wave_peek=False` by default).

## 2. Game Directory & Zero-Destructive Hook Isolation
- **Read-Only Game Install**: NEVER modify, overwrite, unpack into, or drop files into the Steam game install directory.
- **Reversible Mounting**: Inject the Lua adapter solely via `scripts/launch_kr<N>.cmd` (N = 1, 2, 3) configured in Windows Steam Launch Options (`"D:\My Coding\KingdomRush12356\scripts\launch_kr<N>.cmd" %command%`), which sets `LUA_PATH` to `adapters\kr<N>\?.lua;adapters\love2d_common\?.lua;;` (absolute paths) and forwards `-custom_script kr_ai_bridge -windowed`. Rollback = clear Steam Launch Options.

## 3. Save File Physical Isolation (Hard Redline)
- **Main Save Protected**: `%APPDATA%\kingdom_rush_origins\slot_1.lua` is the user's real progress and is synced by Steam Cloud (`steam_autocloud.vdf`). NEVER write to, overwrite, or play on Slot 1.
- **Disposable Slot Only**: Development and AI runs MUST exclusively use **Slot 3** (`slot_3.lua`). The adapter MUST verify `storage.active_slot_idx ~= 1` before allowing any gameplay write/restart action (fail-fast error if Slot 1 is active).
- **Pre-Test Backup**: Before the first live write test, back up `%APPDATA%\kingdom_rush_origins\` outside the game/save folder.
- **No Save Pollution**: NEVER store custom bridge fields, notes, or metadata inside game save tables (`slot_*.lua`, `global.lua`, `settings.lua`). Keep all AI state/blackbox logs inside this repository (`runs/`, `notes/`).

## 4. Engineering & Verification Iron Rules
- **Plan First (<= 5 lines)**: Before writing code in any phase, present a concise plan (<= 5 lines) and wait for user approval.
- **Strictly Grounded**: Verify every Lua symbol, table key, file path, and runtime behavior empirically against local binaries/runtime; never guess from memory.
- **Minimal Diff**: Keep each vertical slice small, single-purpose, and free of unrelated edits.
- **Fail-Fast / Zero Silent Swallowing**:
  - Never swallow errors with bare `except:` or ignored `pcall` returns.
  - Validate screen state (`game` active, `game_outcome == nil`), entity IDs, gold/cooldown/terrain legality before executing native actions; return explicit structured error codes (`NOT_IN_BATTLE`, `SLOT_1_PROTECTED`, `INSUFFICIENT_GOLD`, `INVALID_TARGET`, etc.).
- **Verify via CLI**: Every phase must ship with deterministic CLI verification commands (unit/protocol checks + live smoke test) run before reporting done.

## 5. Local Python & MCP Environment Policy
- **Forbidden**: NEVER invoke bare `python` (resolves to broken `WindowsApps\python.exe` stub).
- **Mandatory Isolation**: Always bootstrap with `py -m venv .venv` (Python 3.15.2 x64) and execute via `.venv\Scripts\python.exe`.
- **MCP Baseline**: Pin `mcp>=2.0,<3` (`MCPServer` API; precompiled `py3-none-any` + `cp315-win_amd64` wheels verified on PyPI). Do not install project deps into global Python.
