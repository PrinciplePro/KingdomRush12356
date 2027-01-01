# AGENTS.md — Kingdom Rush AI project guardrails

Read [HANDOFF.md](HANDOFF.md) for the current working tree and verification status. Use [CONTEXT_MAP.md](CONTEXT_MAP.md) to find the owning code, native evidence and regression tests.

## 1. Scope and interfaces

- Support **KR1** (`246420`), **KR2 Frontiers** (`458710`) and **KR3 Origins** (`816340`). Keep scope minimal. KR4/KR5 adapters or speculative abstractions require explicit user approval.
- Keep title-specific glue in `adapters/kr1/`, `adapters/kr2/` and `adapters/kr3/`. Shared Lua lives in `adapters/love2d_common/`. Shared Python lives in `tactics/` and `mcp_bridge/`. Only loopback NDJSON on `127.0.0.1:18770` connects Python to the game. The MCP client uses stdio.
- Keep `heroes` and `abilities` as arrays, including empty rosters, clones, spells, reinforcements and hero ultimates. Derive legal `build_options`, `upgrade_options` and `power_options` from runtime menus, locks and entity state. Preserve string holder IDs and leading zeros. Never hardcode tower enums.
- Expose exactly four gameplay tools. `observe` summarizes the live board compactly. `inspect` provides targeted read-only detail. `act` submits allowlisted native orders and stops on the first error. `execute` advances to a stop and returns a fresh digest. Never expose `run_lua`, arbitrary Lua, shell commands, raw memory access or gold/HP edits.
- Default to blind play, observed evidence, post-battle attribution, stage notes and retry. Keep `allow_wave_peek=False`. Only an explicit opt-in to `inspect(target="waves", allow_wave_peek=True)` may expose the wave table. Never use unseen waves to seed advice, observed enemies or notes.
- Keep tower comparisons in `inspect(target="tower", holder_id=...)`. Preserve the single centerline in `state.paths`. Keep parallel-track checks in Lua tower detail and omit empty warnings. See [coverage semantics](CONTEXT_MAP.md#tower-coverage).

## 2. Steam installation and launch

- **Read-only installs.** Never modify, overwrite, unpack into or drop files in any Steam game directory.
- Mount only through Steam Launch Options with `"D:\My Coding\KingdomRush12356\scripts\launch_kr<N>.cmd" %command%` for N = 1, 2 or 3. The wrapper sets absolute `LUA_PATH` entries for the title and shared Lua, then forwards `-custom_script kr_ai_bridge -windowed`. Clear the launch option to roll back.

## 3. Save isolation

- **Never play on, overwrite or otherwise modify Slot 1.** The three save roots under `%APPDATA%` are `kingdom_rush`, `kingdom_rush_frontiers` and `kingdom_rush_origins`. Treat `slot_1.lua` and Steam Cloud data as protected.
- **Only numeric `storage.active_slot_idx == 3` permits gameplay writes.** Use disposable `slot_3.lua` for all development and AI play. Keep `TacticalSession._require_slot3` and Lua `M.assert_write_allowed`. Enforce the same slot check for pause control, automatic pauses and deferred restarts. Fail closed for missing, invalid or other slots.
- Before the first live write test for a title, back up its save directory outside the game and save trees. Check [historical backups](HANDOFF.md#save-baselines) before testing.
- Never put bridge state, notes or metadata into `slot_*.lua`, `global.lua` or `settings.lua`. Keep runs, notes and overlays in the per-game directories resolved by `TacticalSession._resolve_game_dirs` under `--data-dir` or the repository defaults.

## 4. Engineering and verification

- **Plan first.** Before writing code in any phase, present a plan of at most five lines and wait for user approval.
- Verify Lua symbols, table keys, file paths and behavior against local binaries or runtime evidence. Keep each change small and single-purpose. Inspect `git status --short` first and preserve unrelated working-tree changes.
- Validate the game screen, outcome, UI gates, IDs, gold, cooldowns and terrain for each native command. Preserve explicit restart handling and structured errors such as `NOT_IN_BATTLE`, `SLOT_1_PROTECTED`, `SLOT_3_REQUIRED`, `NO_ACTIVE_SLOT`, `INSUFFICIENT_GOLD` and `INVALID_TARGET`.
- Never swallow errors with a bare `except:` or ignored `pcall` result. Retry reads only. A missing write receipt leaves settlement unknown.
- Compare snapshot candidates with the **working files from the start of the task**, including earlier uncommitted edits. Show the exact differences and obtain user confirmation before replacing only approved snapshots. Never refresh the whole directory blindly.
- Verify each phase via deterministic CLI unit/protocol checks and a live smoke test. Record commands and outcomes. If live verification is unavailable, identify the blocker and leave that check explicitly pending. See [verification](HANDOFF.md#verification).

## 5. Local Python and MCP

- Use `.\.venv\Scripts\python.exe` for every script and test. Never invoke bare `python` or install project packages globally.
- Only bootstrap a missing environment with `py -m venv .venv` (Python 3.15.2 x64). Install [requirements.txt](requirements.txt) inside it with `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`. Keep `mcp>=2.0,<3` (`MCPServer` API) and `pillow>=12.0`.
