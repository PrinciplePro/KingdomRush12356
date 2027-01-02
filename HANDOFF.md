# HANDOFF.md — Kingdom Rush tactical companion

**Phases 1–3 accepted after [offline tests](#offline-baseline) and [KR1 and KR3 Slot 3 smoke tests](#live-acceptance)** · [Safety and contribution rules](AGENTS.md) · [Source and test index](CONTEXT_MAP.md#where-to-look)

## Start here

1. Run `git status --short` first in `D:\My Coding\KingdomRush12356`. Preserve the working tree. For engineering work, freeze the working snapshots before editing and follow the [approval gate](#verification) for any replacement.
2. **Future live checks require separate authorization.** Run one title at a time with isolated repository-local test data. Follow [launch and reload](#launch-and-reload), check [save baselines](#save-baselines) and verify the title, numeric Slot 3 and board before any write.
3. Leave Steam files, saves, the external gameplay sandbox, prompts, SOPs and reports untouched. Prompt and SOP edits require a separate request.
4. Phase 4 and KR5/KR6 are deferred. **P3c remains on hold pending separate approval.**

## Offline baseline

The accepted code baseline is `4ca51a70c3a1d3cbb4e87116a3300068df04ffe1`. All three phases kept the four-tool interface and all 19 reviewed snapshots unchanged.

| Phase | Commit | Full suite | Accepted behavior |
| --- | --- | --- | --- |
| 1 | `4e5fbb3` | 374/374 | [Standing orders](CONTEXT_MAP.md#standing-orders) share entry guards, including `take_block` for `tower_unblock` alone. `write_rejected` distinguishes a pre-write veto from uncertain settlement. Watch failures yield `WATCH_ERROR` and retire private watches. [Run evidence](CONTEXT_MAP.md#run-evidence) covers optional `pause_tick` and `Executor.interrupted_pause`. |
| 2 | `128ec07` | 403/403 | [MCP cancellation](CONTEXT_MAP.md#cancellation-and-connection-ownership) reaches all four tools through `_cancellable` and `CallCancellation`. `SESSION_BUSY` protects one session. Lua `Orders.scope` enforces `ORDER_BUSY`, protects event acknowledgements and gates a pause on disconnect during advancement. |
| 3 | `4ca51a7` | **418/418** | [KR3 hero spells](CONTEXT_MAP.md#kr3-hero-spells) remain manual. All 16 heroes were checked at ranks 0 and 3. Native vetoes map to `INVALID_TERRAIN`, `NO_VALID_ENEMY` or `INVALID_TARGET`. Air checks preserve unknowns. The first-cast display corrects the two-second placeholder. |

The 2027-01-01 [standing orders](#standing-orders) milestones remain frozen. `438e172` contains P0 and P1. `1f5ae20` contains [P2](P2_PURCHASE_QUEUE.md), both live-test fixes, regressions and the approved tool snapshot. `664b783` contains [P3a](#p3a-acceptance) and the waypoint cache fix. `48164f0` contains [P3b](#p3b-acceptance). Preserve their [combined behavior](CONTEXT_MAP.md#standing-orders).

## Live acceptance

On 2027-01-02 the user accepted phases 1–3 after both Slot 3 runs at `aa02689` (code unchanged since `4ca51a7`). Each game ran separately through its Steam wrapper. The checks verified the launch chain, live Lua capabilities, repository module paths and four-tool schema in fresh MCP stdio sessions. Before any write, `observe(since_event_seq=0)` confirmed the title, level and numeric Slot 3 without acknowledging events. Both [Slot 1 hashes](#save-baselines) matched the backups before, during and after testing. All 19 snapshots stayed unchanged.

Both runs used campaign difficulty 3 and ended paused in progress. Each local, Git-ignored directory contains `report.md`, `audit.json`, `launch.json`, `identity.json`, `stdio_tools.json`, per-call traces and `post_close.json`. See the [trace index](CONTEXT_MAP.md#live-traces) for individual checks.

| Game and evidence directory | Observed results |
| --- | --- |
| KR1 L12 · Elora · `runs/live_smoke_kr1_20270101_234611/` | All 16 ordinary advances preserved the legacy format. All four order types ran individually and in three pairings. The audit matched 87 actions and 55 decisions. All 32 resumes respected the remaining budget. Calls 006 and 017 ended one frame past the nominal duration. All 16 leak stops under orders vetoed further actions and resumes. Wave 9/15, tick 18016, 19/20 lives, 226 gold. |
| KR3 L03 · Arivan · `runs/live_smoke_kr3_20270102_000053/` | Rank 0 `power_3` showed 80 s before first use and `can_hit_air=true`. MCP rejected automatic use. Invalid terrain consumed nothing. One manual cast entered cooldown on the same tick, held at 80 s while paused and fell to 78.79 then 75.63 s with `store.ts`. Three purchases and a combined retreat and reinforcement passed. The audit matched 13 actions and 6 decisions. Wave 1/10, tick 3417, 20/20 lives, 120 gold. |

**Both titles.** Concurrent calls on the same session failed fast with `SESSION_BUSY`. Another connection could read without acknowledging events. Writes, pause control, configuration and acknowledgements returned `ORDER_BUSY`. MCP cancellation and abrupt connection loss during advancement each paused the game without a fabricated `last_auto_pause`. Repeated probes and successful reauthorization showed no residual private watches or late writes. The separate [focused tests](#verification) passed 65/65 for phases 1–2 and 15/15 for phase 3.

**Limits.** No KR2 run, complete level, restart, wrong-slot write attempt, injected watch failure or lost in-flight receipt. The normal sandbox MCP client was outside the test. KR3 covered Arivan's air annotation and part of one cooldown. Other heroes, `NO_VALID_ENEMY`, Rag's terrain priority and actual anti-air damage retain offline evidence only for this revision.

## Standing orders

The design is **方案 B-轻**. The AI chooses each goal and target. A local executor can carry out a bounded, explicitly authorized sequence while the native game is paused. Every `execute` returns control to the AI and ends the authorization. The four MCP tools remain `observe`, `inspect`, `act` and `execute`.

| Milestone | Evidence and decision |
| --- | --- |
| P0 historical KR1 L10–L12 | 527 decisions, 524 nonterminal stops, 700 commands. Of 114 candidates, 86 were purchase-only (18/20/48 by level) and 28 unblock-only. All 5 labeled conflicts were detected. These are potential savings from past actions. [Baseline script](scripts/standing_orders_baseline.py) and [regressions](tests/test_standing_orders_baseline.py) preserve the counting rules. |
| P1 first smoke | KR1 L12 Slot 3 produced 22 `UNSETTLED` handoffs at the first tower. Native clicks had been accepted while the tower was still visibly blocked. Waiting out the animation with paused microsteps would delay leak protection. |
| P1 fix and acceptance | Confirm a legal click transition, detached proxy and native release animation. Track the same blocker through fresh state reads. Resume on the final click tick. [Native tests](tests/test_standing_orders_lua.py) cover Vez'nan, JT, timeouts, staggered locks and timed locks across all three titles. **226/226 offline tests passed.** |
| P1 live retest | KR1 L12 campaign, difficulty 3, Slot 3. All 31 clickable stops recovered, including 30 multi-tower stops and 12 eight-tower stops. 190 unique blockers, 570 clicks, 31 resumes. All 12 eight-tower stops resumed with four clear and four releasing. The last 13 non-clickable towers with hidden GUI produced `unsafe_pause`, zero clicks and zero resumes. Last observation was paused at tick 53430, 20/20 lives, no outcome. Treat this as historical evidence only. |

### P1 decisions to carry forward

- Preserve P1-only behavior including strict settlement, one burst per blocker, `MAX_ACTIONS=32`, `MAX_CLICKS=10` and `MAX_RESUMES=8`.
- All 31 remaining budgets matched native receipts. Call #94 handled 28 towers and four resumes in exactly 3600 ticks over 60 seconds. The user accepted call #66's single extra 60 Hz tick as frame-boundary rounding. No follow-up on #66.
- No `board_changed`, `resume_limit`, `UNSETTLED` or `early_stopped` occurred on retest. No live click overlapped a level-up. Preserve the existing failure and handoff rules. Only offline tests exercised some of these boundaries.
- Local evidence is optional. Git ignores `runs/`. On the original machine see `runs/p0_p1_01a2cfb8/baseline.jsonl`, `runs/p1_kr1_l12_20270101_2025/report.md`, `runs/p1_releasing_01a2cfb8/verification.md` and `runs/p1_l12_retest_20270101_2124/report.md` with `stops.csv`, `clicks.csv` and `budgets.csv`.

### P2 accepted behavior

- Only `execute(standing_orders=...)` grants authority. Omitted, null or empty orders keep the legacy payloads and blackbox format. Supply at most one order of each type. P1, P3a and P3b require the `tower_blocked` trigger. Omit `gold_trigger` with a queue, including an explicit zero.
- The queue holds 1–16 FIFO items for `build_tower`, `upgrade_tower` (including paid `tw_unblock`) or `buy_tower_power`. Use the exact holder string and native template or power. Recheck price, cap and reserve on each step. A funded next item can execute at the same stop. Construction uses a guarded native completion stop. An explicit caller request for completion always hands back.
- Validate all simultaneous reasons before any automatic action. For P1 with P2, click first, then recheck the head. Do not buy on a still-blocked tower. Keep one budget across clicks, purchases and resumes. An empty queue drops its internal triggers and continues within the remaining time, retaining P1 if authorized.
- On handoff read `standing_orders.executed`, `remaining`, `resumes` and `handoff`. On an execution error check `error.detail.standing_orders`. A retained head flagged `head_unconfirmed` may already have taken effect. Inspect the tower, rank, spent gold and balance before deciding what to authorize next. No automatic retry or carry-over.

### P2 acceptance evidence

Both live runs used **KR1 L12 campaign, difficulty 3, numeric Slot 3**, isolated repository-local data directories and no hidden wave table. The protected Slot 1 hash matched before and after each run. Call numbers are local to their run.

| Stage | Evidence |
| --- | --- |
| Initial implementation | 36 new tests, 85/85 focused. The first full run differed only on the tool schema. After approval of that file alone, 262/262 passed. |
| First live smoke | 130 calls. Of 32 purchases, 30 confirmed and two stopped safely as `UNSETTLED`. Verified native construction, two power ranks, reserve, rearming, risk vetoes, release handoff and queue expiry. Call 116 exposed early timeout on takeover. Left paused at wave 9, 19/20 lives. |
| Fix A, concurrent income | Calls 085/104 showed 160 invested but a net debit of 156. The original income source is unknown. Reconcile native reward signals, wallet at each microstep, target and investment. Keep strict failure on unexplained differences. Retest 044 and 076 confirmed **71 − 70 + 2 = 3** and **482 − 230 + 25 = 277**. |
| Fix B, takeover clock | A fresh `take_block` anchors to the current `tick_ts`. Offline, a 4-second prior segment followed by a 3-second budget consumed 180 ticks. In retest 082→083, 751 prior ticks preceded a fresh 180-tick budget. Two releases, an upgrade and a skill used 13 ticks. The remaining 167 ticks ran to the deadline. |
| Final retest | 92 tool calls, 38 with queues, 35 confirmed purchases (7 builds, 20 upgrades, 8 powers), 6 unblock bursts, 32 resumes, 108 matching blackbox actions. Zero failures or `UNSETTLED`. Last observed paused at tick 21047, wave 9/15, 20/20 lives, 82 gold, no outcome. |

**Original P2 limits.** Both runs used the repository MCP server's `call_tool` against the live Lua bridge. They did not cover a complete campaign, stdio, KR2/3, paid foundations, simultaneous income during a power purchase, exact simultaneous block and gold triggers, missing receipts or slot rejection. See [later live checks](#live-acceptance) for stdio and KR3 purchases. Unexplained income still stops the queue.

The [P2 record](P2_PURCHASE_QUEUE.md) indexes the local logs, receipts and CSV files. Its final results supersede the earlier reports' provisional approval status.

### P3a acceptance

The user authorized freezing P3a after the targeted KR1 retest passed. A single `hero_retreat` names one living non-clone hero, an explicit HP fraction `0 < hp_lte < 1`, an exact destination and `max_actions=1`. Omit `hero_low_hp`, including zero. Keep `hero_died`, `hero_ready`, `leak_danger`, `life_lost`, `tower_blocked` and `tower_destroyed` enabled. Initial low HP hands back without advancing. Only an authorized low-HP edge can trigger the move. Retreat never returns the hero to combat or casts an ability. `power_1` and `power_3` remain permanently manual.

An unowned reason vetoes all follow-ups. Otherwise a witnessed retreat takes priority over reinforcements, unblock and FIFO purchases, including low HP detected during settlement. All four orders share 32 actions, 8 resumes, one simulation deadline and one watchdog. A confirmed rally order is `move_accepted`. Verify actual arrival separately. Inspect the hero before any new decision if `move_unconfirmed` is set. Never replay an order from the report.

| Verification | Result |
| --- | --- |
| First KR1 L12 Slot 3 smoke | Eight retreats reached their targets, four direct and four via T6. Call 023 ran 3,600 ticks. Call 063 combined one retreat, six unblock bursts and two purchases. Three leaks, no hero deaths. Adjacent coordinates exposed a shared native path cache. |
| Cache fix | Reproduced on three native LuaJIT VMs. Isolate each shortlist check, retreat probe and guarded move from the original cache. Restore its exact reference before returning or propagating a pathfinder error. |
| KR1 L12 Slot 3 targeted retest | Five alternating probes at tick 3354. After low-HP handoff at 4806, manual movement reached (748,299) by sample 5121. At 5212 a new order witnessed 191/270 HP, accepted T6 back (703,111) and resumed once. First sample there was 5340. Paused at 5781 with 20/20 lives and 270/270 HP. All 16 action records matched, Slot 1 unchanged. |

Both sessions used the repository MCP server with a live KR1 bridge, difficulty 3 and isolated data directories. They did not cover low HP during settlement, KR2/KR3 or failure injection. The [later KR3 run](#live-acceptance) confirmed retreat with reinforcements. Local evidence under ignored `runs/` includes `p3a_kr1_l12_live_20270101_1909/report.md`, `p3a_waypoints_0011bd09/verification.md` and `p3a_kr1_l12_retest_20270101_1956/report.md`.

### P3b acceptance

The user approved the tool snapshot, then accepted the KR1 Slot 3 smoke test and froze P3b. One [conditional reinforcement order](CONTEXT_MAP.md#conditional-reinforcements) permits only `ability_id="power_2"` with integer `slot=2`. Specify `blocked_ground` or `ground_intercept`, an active path, inclusive node interval, exact world point, radius, enemy count and `max_actions` of 1–8. Keep the six P3a protections enabled. A ready match at entry hands back immediately. Every leak alarm vetoes all automatic actions and resume.

A `cast_confirmed` report proves the native cast and same-frame cooldown. Check the receipt and fresh paused board. The bridge does not enumerate spawned reinforcement IDs. On `cast_unconfirmed`, settlement is unknown and no cast can be retried. Unused counts expire on return. Disconnect clears the watch.

| KR1 L12 campaign, difficulty 3, Slot 3 | Evidence |
| --- | --- |
| Preflight and cap | Calls 003 and 015 rejected bad terrain, 004 rejected a locked ability and 017 handed back an initial match without advancing. Call 022 cast twice in 60 s, 10.001553 s apart on `store.ts`. No third cast or carry-over to the no-order control. |
| Reconciliation | 121 main records included 89 successful standing-order writes. All 18 casts (15 intercepts, 3 blocked) confirmed without stepping. Also 18 purchases (5 with concurrent income), 6 unblock bursts, 4 retreats and 43 resumes. Four separate manual `power_1` casts bring the total to 125. |
| Combined protection | Call 070 handled 2 casts, 4 unblock bursts, 2 purchases, 1 retreat and 7 resumes in one 45 s window. All 18 leak stops under reinforcement authority, 11 involving flyers, handed back with no further automatic writes. Call 068 stopped two ticks after a cast. |
| Timing and final state | All 43 resumes preserved the deadline. Calls 022 and 049 ended one 60 Hz tick beyond the integer duration, consistent with native frame rounding. Paused on `leak_danger` at wave 9/15, tick 25610, 20/20 lives, 353 gold and 370/370 hero HP. No leaks or hero deaths. Slot 1 hash unchanged. |

The original P3b smoke used the repository MCP server's `list_tools` and `call_tool` with live Lua and isolated data. The external client still listed P3a. That run did not exercise simultaneous collisions, triggers during settlement, disconnects, lost receipts or KR2/KR3. See [later live checks](#live-acceptance) for fresh stdio sessions, a simultaneous leak alarm, disconnects and KR3. Local evidence under ignored `runs/` includes `p3b_offline_3a3c1075/` (pre-approval verification, native traces, hashes and `full_approved.log`) and `p3b_kr1_l12_live_20270101_2048/` (`report.md`, `audit.json`, per-call traces and `post_close.json`).

## Earlier geometry and combat work

The P0/P1/P2-A/P2-B labels in this section belong to the older **route coverage** work. The new P2 concerns purchases. The geometry scoring decision remains closed.

| Area | Current behavior and evidence |
| --- | --- |
| [Road geometry and map](CONTEXT_MAP.md#routes-and-map) | Full centerlines replace coarse chords. `start_node` frames the visible entrance. Edge holders, heroes and rallies stay in frame. Same-battle running polls omit paths. KR1 L10 went from 51 to 437 points and 1,602 to 11,892 bytes for `paths`. The wave-zero overlay went from 1024×548 at 0.5910 to 1024×660 at 0.8233 px per world unit. |
| [Tower inspection](CONTEXT_MAP.md#tower-coverage) | P0–P1 added per-path lengths and existing rally coverage. P2-A added sparse `partial_paths` and `current_partial_paths` in `upgrade_analysis`. P2-A leaves ordinary state, `observe` and path payloads unchanged. No extra track arrays cross the bridge. |
| [Leak alerts and anti-air](CONTEXT_MAP.md#stops-and-air-defense) | Warning and critical node thresholds reset to 30/10 per battle. ETA defaults to 5/2 s per advance. A flier's last anti-air window can trigger an earlier warning. Check `air_coverage`, `aa_window_sec` and `rain_target` before attributing a leak. |
| [Hero activity](CONTEXT_MAP.md#hero-activity) | Idle, lack of contact, support and XP stalls have separate evidence. Candidate points outside friendly tower range consume no movement checks. Hints remain optional at existing stops. |

**Regression example, KR1 L10.** With an unboosted tier-one archer at T10 (range 140), deduplicated road length changed from 97.2 to 133.1. P1 contributes 52.4 and P2 contributes 80.7. The three P1 tracks have 7/0/10 nodes in range, so the build option flags `[1]`. Tier two reaches 12/7/14 and clears the warning without gaining a new path. T12 tier one flags `[2]` and T11 tier two flags `[1]`. These cases are test fixtures, never placement rules.

The corrected geometry also recovered short intersections in KR1 L09, L11 and L12. L10 T13 gained a choke marker with the existing formula. **P2-B is closed.** The fixed bonus stays unchanged. No cross-route utilization score or multi-level upgrade forecast was added.

## Launch and reload

1. Launch only one title at a time. All use `127.0.0.1:18770`. Use the matching Steam Launch Option below. Clearing it removes the hook.
2. Use disposable **Slot 3**. Verify the title and numeric slot before any gameplay write. Back up the relevant saves before the first live write test. Check [save baselines](#save-baselines).
3. Run the `kingdom-rush-tactics` MCP server over stdio from the repository root. If the client starts elsewhere, set its working directory or `PYTHONPATH` to `D:\My Coding\KingdomRush12356`.

| Title | Steam Launch Options |
| --- | --- |
| KR1 | `"D:\My Coding\KingdomRush12356\scripts\launch_kr1.cmd" %command%` |
| KR2 | `"D:\My Coding\KingdomRush12356\scripts\launch_kr2.cmd" %command%` |
| KR3 | `"D:\My Coding\KingdomRush12356\scripts\launch_kr3.cmd" %command%` |

```powershell
.\.venv\Scripts\python.exe -m mcp_bridge.server --data-dir "D:\My Coding\AI-GamePlay-Sandbox\KingdomRushPlay"
```

For a future approved live check, restart the game through Steam after Lua changes. Restart the MCP process after Python changes and refresh the client's tool list. Verify the actual tool schema and Lua capabilities. The bridge version `0.9.0` alone cannot identify the installed changes. P2 requires `guarded_purchases=true` on the internal purchase probe. P3b requires `reinforcements` in the `execute` schema and `guarded_reinforcements=true` on the internal paused Slot 3 reinforcement probe. Use a fresh repository-local data directory for isolated tests. The sandbox path above is the normal gameplay configuration.

## Gameplay workspace

- `--data-dir` takes the **parent** shown above. `GAME_DIR_NAMES` selects `KR1/`, `KR2 Frontiers/` or `KR3 Origins/`. Each contains `runs/`, `notes/` and, after rendering, `latest_overlay.png`. Without the flag, defaults are `runs/<game_id>/` and `notes/<game_id>/` in this repository, with the overlay under runs.
- The six formal gameplay documents live outside this repository. Each title directory has `启动提示词 KR1.MD`, `启动提示词 KR2.MD` or `启动提示词 KR3.MD` and its own `GLOBAL_SOP.md`. The revised prompts have 76/76/75 lines and the SOPs have 39/39/38, below the 40-line limit. `Temp/` is outside this set.
- The prompts' `接管` step 6 calls for **one or two filtered tower queries** at key opening placements, cross-route or non-choke comparisons, range upgrades and exit defense. Consult the SOP's `火力与拦截` section for partial coverage, rally protection and upgrade value. Written guidance alone cannot establish what a live agent actually queried.

## Operating notes

1. Start with `observe(include_map=True)` for a digest and PNG. Read `inspect(target="loadout")` for mode caps, effective upgrades, heroes and abilities. Tutorial heroes may arrive late. Check `abilities[].usable` and `reason` at wave zero.
2. Use `inspect(target="tower", holder_id="T10")` with the observed slot string. Compare [the current tower and immediate options](CONTEXT_MAP.md#tower-coverage), including `rallies_covered` and possible blind spots. Inspect powers and `special_holder` costs the same way. Use `inspect(target="topology")` when the digest and map leave a wider question. An unfiltered tower request returns every tower.
3. Use `act(orders=[...])` for native orders. Dismiss a notification before advancing. Check the receipt of each purchase. `settled=false` means pending and a lost response leaves the result unknown. Never blindly repeat a write. Use `click_entity` only for exposed tactical interactions. Paid hires and attacks use `buy_tower_soldier` and `buy_tower_attack`.
4. Use `execute(max_seconds=...)` to reach the next stop. Explicit `pause_on` replaces defaults. Check the skull preview at `next_wave_ready` and treat `position_hint.order` as advisory. If a cutscene hides the GUI, advancing can stop at `cutscene_ended`. Review `inspect(target="blackbox")` or terminal attribution and [evidence limits](CONTEXT_MAP.md#run-evidence) before recording adjustments.

**Aimed towers.** KR1 L09 Sunray T71 uses `buy_tower_power` with `power="ray"`. Once `special_actions[].ready` is true, inspect that tower for fresh `tower.aim_points`. Send coordinates to `point_tower`. The observed enemy ID is informational. A settled shot confirms consumption only. KR2 Neptune accepts ground points. See [native targeting](CONTEXT_MAP.md#sunray-and-neptune-point-orders).

**Interrupted runs.** A meaningful unfinished run saves as `in_progress` on disconnect, battle switch or orderly close without updating stage notes. Reconnecting to the same battle can reuse the file. A forced process kill can lose unsaved evidence. An explicit `restart_level` closes the attempt and counts in the note.

**Corrupt notes.** Preserve the file. `observe` and `execute` can return `note_error` while `inspect(target="notes")` returns `NOTE_CORRUPTED`. Settlement preserves the run with a null `attempt_id` and reports any `unsaved_adjustments`. Repairing a note does not retroactively add that attempt.

## Verification

At `4ca51a7` both full offline runs passed **418/418** with zero skips. Independent SHA-256 comparisons matched all 19 reviewed files. For reproduction, use the project environment from the repository root. The first three commands cover the [new regression modules](CONTEXT_MAP.md#where-to-look) in phase order.

```powershell
.\.venv\Scripts\python.exe -B -m unittest tests.test_order_guards tests.test_order_boundaries tests.test_order_settlement tests.test_order_watches
.\.venv\Scripts\python.exe -B -m unittest tests.test_mcp_cancellation tests.test_session_isolation tests.test_order_ownership tests.test_order_connections
.\.venv\Scripts\python.exe -B -m unittest tests.test_kr3_ultimates tests.test_kr3_ultimate_targets tests.test_kr3_air_interactions
.\.venv\Scripts\python.exe -B -m unittest tests.test_reinforcements
.\.venv\Scripts\python.exe -B -m unittest tests.test_hero_retreat tests.test_hero_positions
.\.venv\Scripts\python.exe -B -m unittest tests.test_purchase_queue tests.test_standing_orders tests.test_standing_orders_lua tests.test_standing_orders_baseline tests.test_batch3c tests.test_contracts
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
```

- **Snapshots.** The 19 reviewed files cover six responses per title (`idle`, `busy`, `card`, `writes`, `errors`, `tool_text`) and [mcp_tools.json](tests/snapshots/mcp_tools.json). P3a changed only the approved tool snapshot (+101/−2). P3b changed only the approved `execute` schema in the same file (+78/−2). Its current SHA-256 is `A284C76B93FACE3ABD19ECE68CDE822762FEA63ED45F47BB1441C821D01F9F8F`. The other 18 files match the P3a baseline byte for byte.
- **Approval gate.** Freeze the actual working files at task start. Put `KR_SNAPSHOT_OUT` in a separate, fresh, existing system-temp directory. Run the full suite. [snapshots.py](tests/support/snapshots.py) still compares candidates to the reviewed files and truncates failure output at 80 lines. Compare the two directories independently, including added and removed files. Show complete diffs and wait. Only after explicit approval replace the named files, clear the temporary variable and rerun the full suite.

### Earlier verification

- P1 passed 226 full tests and P2 passed 273. P3a added 36 tests and four cache regressions. The retreat and positioning suite passed **49/49**. P3a full runs with a candidate directory and with `KR_SNAPSHOT_OUT` unset each passed **313/313**, zero skips. P3b added 25 tests. After replacing only the approved tool snapshot, the full suite passed **338/338** with `KR_SNAPSHOT_OUT` unset, zero skips.
- The 2026-12-31 suite passed 193 tests, including local LuaJIT fixtures for all three games, loopback protocol checks and the four-tool interface. `tests.test_batch3b.Batch3B.test_observe_bytes_l02_campaign` pins L02 wave-zero UTF-8 text without notes or overlay at 5,376 / 9,939 / 8,126 bytes for KR1/2/3.
- **Earlier geometry validation.** Complete centerlines matched native nodes in 13 stages. The separate P2-A check covered L01–L10 in each title. Of 2,563 center-covered tower/option and route combinations, 316 showed a bypass. All 398 holders across 124 paths matched the independent check. These counts measure geometry only. Local, ignored reports are `runs/geometry_01a2c9d9/verification.md` and `runs/p2a_01a2c9d9/verification.md`.
- **Geometry snapshots.** Geometry P0–P1 changed nine files (`idle`, `busy` and `tool_text` for each game). Geometry P2-A changed only the `inspect` description in `mcp_tools.json`.
- **Live read-only sample.** On 2026-12-31 a Slot 3 KR1 L03 bridge returned 318 and 264 center nodes with `start_node` 9 and 8. A paused same-epoch poll retained paths. Filtered T2 and T7 reads each returned three build cards with per-path coverage in local analysis. Neither sample triggered a parallel-track warning.
- **Geometry sample limits.** Positive parallel-track warnings, path omission during a moving poll, KR2/3 geometry and a complete gameplay write/restart cycle remain outside this read-only sample. Run [smoke_phase3.py](scripts/smoke_phase3.py) only in a prepared disposable KR3 Slot 3 battle. It places orders and restarts the level. Keep its default temporary output away from real gameplay notes. `smoke_phase1b.py` also writes and restarts. The older `smoke_phase1a.py` opts into wave peek and changes pause state.

## Save baselines

The [accepted live checks](#live-acceptance) reconfirmed the KR1 and KR3 Slot 1 checksums below. KR2 retains its historical baseline. Local ignored backups are `backups\pre_phase1b_20261226_172538` (KR3) and `backups\pre_kr1_kr2_20261226_201332` (KR1 and KR2).

| Game | Protected save | Historical SHA-256 |
| --- | --- | --- |
| KR1 | `%APPDATA%\kingdom_rush\slot_1.lua` | `75F4FE87946FD3450E8CF75410AFFA77D6752F0DB2654C2EB1CCB681BFABB0C8` |
| KR2 | `%APPDATA%\kingdom_rush_frontiers\slot_1.lua` | `76C8324B38A31E3DBBCE852586FF4E30E5CFFB107E431D915EA1883ED15DE950` |
| KR3 | `%APPDATA%\kingdom_rush_origins\slot_1.lua` | `0970D9B6B666A1D95B0A17EC84168544F4183D72B9EE0C853168DB024B12E5D3` |
