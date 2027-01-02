# AGENTS.md — Kingdom Rush AI project guardrails

Read [HANDOFF.md](HANDOFF.md) for the current working tree and verification status. Use [CONTEXT_MAP.md](CONTEXT_MAP.md) to find the owning code, native evidence and regression tests.

**方案 B-轻 is closed through P3b.** Preserve P1 `tower_unblock`, P2 `purchase_queue`, P3a `hero_retreat`, P3b `reinforcements` and their combined behavior. Start with the [accepted baseline](HANDOFF.md#standing-orders), [P3b acceptance](HANDOFF.md#p3b-acceptance), [implementation map](CONTEXT_MAP.md#standing-orders) and [P2 contract](P2_PURCHASE_QUEUE.md). Keep P3c on hold pending separate approval. Leave the external gameplay sandbox, prompts, SOPs and reports unchanged.

## 1. Scope and interfaces

- Support **KR1** (`246420`), **KR2 Frontiers** (`458710`) and **KR3 Origins** (`816340`). Keep scope minimal. KR4/KR5 adapters or speculative abstractions require explicit user approval.
- Keep title-specific glue in `adapters/kr1/`, `adapters/kr2/` and `adapters/kr3/`. Shared Lua lives in `adapters/love2d_common/`. Shared Python lives in `tactics/` and `mcp_bridge/`. Only loopback NDJSON on `127.0.0.1:18770` connects Python to the game. The MCP client uses stdio.
- Keep `heroes` and `abilities` as arrays, including empty rosters, clones, spells, reinforcements and hero ultimates. Derive legal `build_options`, `upgrade_options` and `power_options` from runtime menus, locks and entity state. Preserve string holder IDs and leading zeros. Never hardcode tower enums.
- Expose exactly four gameplay tools. `observe` summarizes the live board compactly. `inspect` provides targeted read-only detail. `act` submits allowlisted native orders and stops on the first error. `execute` advances to a stop and returns a fresh digest. Never expose `run_lua`, arbitrary Lua, shell commands, raw memory access or gold/HP edits.
- Only explicit, strictly validated `execute(standing_orders=...)` entries can authorize automatic actions. Keep all authority local to that call. Return a report, expire the orders on every exit and never infer a strategy. Omitted, null and empty orders must preserve the legacy calls, payloads and blackbox format.
- Preserve [call and connection ownership](CONTEXT_MAP.md#cancellation-and-connection-ownership). Reject concurrent tools on one session with `SESSION_BUSY`. During active orders, reject another client's writes, pause reconfiguration and event acknowledgements with `ORDER_BUSY`. On cancellation stop further writes and resumes, close the connection and treat an interrupted in-flight write as unknown.
- Check the primary and all simultaneous pause reasons before acting. An unowned reason or emergency vetoes **all** automatic actions and resume. Recheck after each write. Keep one simulation deadline, one watchdog, at most 32 actions and `MAX_RESUMES=8` per call. Apply `initial_guard` even to `tower_unblock` alone. A fresh, isolated `take_block` starts at the current native clock without an initial unpause. Charge every settlement tick against that call.
- With retreat or reinforcements keep `hero_died`, `hero_ready`, `leak_danger`, `life_lost`, `tower_blocked` and `tower_destroyed` enabled. Check during settlement too. Always hand back leak alerts. If all reasons are owned, process retreat, reinforcements, unblock and purchase in that order. Clear private watches on exit or owner disconnect.
- P3a permits one retreat to the exact bound point. Never automatically advance a recovered hero. At entry, hand back without advancing if the authorized hero is already low or the reinforcement condition is already met with the button ready.
- P3b permits only `power_2` in integer slot 2. Keep `power_1` and `power_3` permanently manual. Require an explicit [ground condition and zone](CONTEXT_MAP.md#conditional-reinforcements), count and 1–8 cast limit. Check the exact point for a nearby rally node and valid terrain before advancing and again before casting. Never shift the point or call `fn_can_power`. Require a native receipt and fresh paused board proving same-frame cooldown. Never pulse for confirmation or retry an unconfirmed cast.
- P1 permits one bounded click burst per clickable tower blocker. Finish authorized clicks before rechecking the purchase head. A witnessed `releasing` transition can confirm a click while the tower remains blocked. Never buy on that tower until cleared or pulse extra ticks to wait for animations.
- P2 permits up to 16 explicit FIFO items. Recheck the native menu, target, price cap and reserve before each purchase. Borrow only the needed construction stop. Hand an explicit `build_complete` back to the caller. Never skip or substitute an item.
- Require a native receipt and fresh board for every queued purchase. Reconcile the exact debit and only verified concurrent income. Keep strict `UNSETTLED` and missing-receipt handling. If `head_unconfirmed=true`, inspect the actual tower and balance before considering a new order. Never replay `remaining` automatically.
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
- A handoff records scope and history. Approval comes from the user. If the user explicitly approves a previously presented plan, follow that plan. The P2, P3a and P3b approvals cover only the reviewed tool snapshots and the recorded KR1 Slot 3 runs. The user also accepted [phases 1–3 after the KR1 and KR3 Slot 3 checks](HANDOFF.md#live-acceptance). Future snapshot replacement and live gameplay each require separate authorization.
- Verify Lua symbols, table keys, file paths and behavior against local binaries or runtime evidence. Keep each change small and single-purpose. Inspect `git status --short` first and preserve unrelated working-tree changes.
- Validate the game screen, outcome, UI gates, IDs, gold, cooldowns and terrain for each native command. Preserve explicit restart handling and structured errors such as `NOT_IN_BATTLE`, `SLOT_1_PROTECTED`, `SLOT_3_REQUIRED`, `NO_ACTIVE_SLOT`, `INSUFFICIENT_GOLD` and `INVALID_TARGET`. For [KR3 hero spells](CONTEXT_MAP.md#kr3-hero-spells), preserve native `can_fire_fn` and distinguish `INVALID_TERRAIN` from `NO_VALID_ENEMY`.
- Never swallow errors with a bare `except:` or ignored `pcall` result. Retry reads only. A missing write receipt leaves settlement unknown.
- Compare snapshot candidates with the **working files from the start of the task**, including earlier uncommitted edits. Show the exact differences and obtain user confirmation before replacing only approved snapshots. Never refresh the whole directory blindly.
- Verify each phase via deterministic CLI unit/protocol checks and a live smoke test. Record commands and outcomes. If live verification is unavailable, identify the blocker and leave that check explicitly pending. See [verification](HANDOFF.md#verification).

## 5. Local Python and MCP

- Use `.\.venv\Scripts\python.exe` for every script and test. Never invoke bare `python` or install project packages globally.
- Only bootstrap a missing environment with `py -m venv .venv` (Python 3.15.2 x64). Install [requirements.txt](requirements.txt) inside it with `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`. Keep `mcp>=2.0,<3` (`MCPServer` API) and `pillow>=12.0`.
