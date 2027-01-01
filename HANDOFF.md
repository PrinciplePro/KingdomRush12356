# HANDOFF.md — Kingdom Rush tactical companion

**2027-01-01 · P1 accepted · P2 purchase queue planned** · [Safety and contribution rules](AGENTS.md) · [Source and test index](CONTEXT_MAP.md#where-to-look)

## Start here

1. Run `git status --short` first in `D:\My Coding\KingdomRush12356`. Preserve the actual working tree. Commit `438e172` contains the P0 analysis, P1 implementation, tests and approved tool snapshot. Later commits may include this handoff. No checkout or reset is needed.
2. **P1 is accepted and frozen.** Read [Standing orders](#standing-orders) and the [code map](CONTEXT_MAP.md#standing-orders). The user wants the next coding conversation to implement the [P2 purchase queue](P2_PURCHASE_QUEUE.md) using the five-step plan after approval. No P2 implementation is present at this handoff.
3. **P2 is offline only.** Use the project virtual environment and the three read-only LuaJIT fixtures. Do not launch, connect to or advance the live game, touch saves or Steam files, write to the gameplay sandbox, edit prompts or SOPs, or start P3. The launch and gameplay sections below are references for a separately authorized session.
4. Preserve a new copy of all working snapshots before editing. [Verification](#verification) describes the approval gate. Stop after presenting exact candidate diffs. Prior approval covered the P1 snapshot only.

## Standing orders

The design is **方案 B-轻**. The AI chooses each goal and target. A local executor can carry out a bounded, explicitly authorized sequence while the native game is paused. Every `execute` returns control to the AI and ends the authorization. The four MCP tools remain `observe`, `inspect`, `act` and `execute`.

| Milestone | Evidence and decision |
| --- | --- |
| P0 historical KR1 L10–L12 | 527 decisions, 524 nonterminal stops, 700 commands. Of 114 candidates, 86 were purchase-only (18/20/48 by level) and 28 unblock-only. All 5 labeled conflicts were detected. These are potential savings from past actions. [Baseline script](scripts/standing_orders_baseline.py) and [regressions](tests/test_standing_orders_baseline.py) preserve the counting rules. |
| P1 first smoke | KR1 L12 Slot 3 produced 22 `UNSETTLED` handoffs at the first tower. Native clicks had been accepted while the tower was still visibly blocked. Waiting out the animation with paused microsteps would delay leak protection. |
| P1 fix and acceptance | Confirm a legal click transition, detached proxy and native release animation. Track the same blocker through fresh state reads. Resume on the final click tick. [Native tests](tests/test_standing_orders_lua.py) cover Vez'nan, JT, timeouts, staggered locks and timed locks across all three titles. **226/226 offline tests passed.** |
| P1 live retest | KR1 L12 campaign, difficulty 3, Slot 3. All 31 clickable stops recovered, including 30 multi-tower stops and 12 eight-tower stops. 190 unique blockers, 570 clicks, 31 resumes. All 12 eight-tower stops resumed with four clear and four releasing. The last 13 non-clickable towers with hidden GUI produced `unsafe_pause`, zero clicks and zero resumes. Last observation was paused at tick 53430, 20/20 lives, no outcome. Treat this as historical evidence only. |

**Decisions to carry forward**

- Preserve P1-only behavior including strict settlement, one burst per blocker, `MAX_ACTIONS=32`, `MAX_CLICKS=10` and `MAX_RESUMES=8`. A shared implementation can evolve for combined orders while P1-only behavior stays covered by its tests.
- All 31 remaining budgets matched native receipts. Call #94 handled 28 towers and four resumes in exactly 3600 ticks over 60 seconds. The user accepted call #66's single extra 60 Hz tick as frame-boundary rounding. No follow-up on #66.
- No `board_changed`, `resume_limit`, `UNSETTLED` or `early_stopped` occurred on retest. No live click overlapped a level-up. Preserve the existing failure and handoff rules. Only offline tests exercised some of these boundaries.
- Local evidence is optional. Git ignores `runs/`. On the original machine see `runs/p0_p1_01a2cfb8/baseline.jsonl`, `runs/p1_kr1_l12_20270101_2025/report.md`, `runs/p1_releasing_01a2cfb8/verification.md` and `runs/p1_l12_retest_20270101_2124/report.md` with `stops.csv`, `clicks.csv` and `budgets.csv`. Earlier reports describe their own test stage. No access to those files or the external sandbox is needed for P2.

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

For a future approved live check, restart the game through Steam after Lua changes. Restart the MCP process after Python changes and refresh the client's tool list. Verify the actual tool schema and Lua capabilities. The bridge version `0.9.0` alone cannot identify the installed changes. The P1 retest used a separate repository-local data directory to isolate its evidence from normal gameplay.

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

From the repository root use the project environment. The accepted P1 baseline passed 226 full and 36 focused tests, with no skipped tests in the full run. The P2 suite will add tests. Record actual counts, failures and skips.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -B -m unittest tests.test_standing_orders tests.test_standing_orders_lua tests.test_batch2
```

- **Snapshots.** The 19 reviewed files cover six responses per title (`idle`, `busy`, `card`, `writes`, `errors`, `tool_text`) and [mcp_tools.json](tests/snapshots/mcp_tools.json). The approved P1 schema addition of 38 lines is already included. Its full file SHA-256 at P1 acceptance was `CB77753A08A31CD1101C2DC72974BD501DF9216C65851B9BEBF4D138BB42D8E6`. The release-animation fix changed zero snapshots.
- **Approval gate.** Freeze the actual working files at task start. Put `KR_SNAPSHOT_OUT` in a separate, fresh, existing system-temp directory. Run the full suite. [snapshots.py](tests/support/snapshots.py) still compares candidates to the reviewed files and truncates failure output at 80 lines. Compare the two directories independently, including added and removed files. Show complete diffs and wait. Only after explicit approval replace the named files, clear the temporary variable and rerun the full suite.

### Earlier verification

- The 2026-12-31 suite passed 193 tests, including local LuaJIT fixtures for all three games, loopback protocol checks and the four-tool interface. `tests.test_batch3b.Batch3B.test_observe_bytes_l02_campaign` pins L02 wave-zero UTF-8 text without notes or overlay at 5,376 / 9,939 / 8,126 bytes for KR1/2/3.
- **Earlier geometry validation.** Complete centerlines matched native nodes in 13 stages. The separate P2-A check covered L01–L10 in each title. Of 2,563 center-covered tower/option and route combinations, 316 showed a bypass. All 398 holders across 124 paths matched the independent check. These counts measure geometry only. Local, ignored reports are `runs/geometry_01a2c9d9/verification.md` and `runs/p2a_01a2c9d9/verification.md`.
- **Geometry snapshots.** Geometry P0–P1 changed nine files (`idle`, `busy` and `tool_text` for each game). Geometry P2-A changed only the `inspect` description in `mcp_tools.json`.
- **Live read-only sample.** On 2026-12-31 a Slot 3 KR1 L03 bridge returned 318 and 264 center nodes with `start_node` 9 and 8. A paused same-epoch poll retained paths. Filtered T2 and T7 reads each returned three build cards with per-path coverage in local analysis. Neither sample triggered a parallel-track warning.
- **Still unverified live.** Positive parallel-track warnings, path omission during a moving poll, KR2/3 behavior on this revision and a complete gameplay write/restart cycle remain outside this read-only sample. Run [smoke_phase3.py](scripts/smoke_phase3.py) only in a prepared disposable KR3 Slot 3 battle. It places orders and restarts the level. Keep its default temporary output away from real gameplay notes. `smoke_phase1b.py` also writes and restarts. The older `smoke_phase1a.py` opts into wave peek and changes pause state.

## Save baselines

Historical Slot 1 checksums below are preserved for reference. This documentation review did not read or write save files. Local ignored backups are `backups\pre_phase1b_20261226_172538` (KR3) and `backups\pre_kr1_kr2_20261226_201332` (KR1 and KR2).

| Game | Protected save | Historical SHA-256 |
| --- | --- | --- |
| KR1 | `%APPDATA%\kingdom_rush\slot_1.lua` | `75F4FE87946FD3450E8CF75410AFFA77D6752F0DB2654C2EB1CCB681BFABB0C8` |
| KR2 | `%APPDATA%\kingdom_rush_frontiers\slot_1.lua` | `76C8324B38A31E3DBBCE852586FF4E30E5CFFB107E431D915EA1883ED15DE950` |
| KR3 | `%APPDATA%\kingdom_rush_origins\slot_1.lua` | `0970D9B6B666A1D95B0A17EC84168544F4183D72B9EE0C853168DB024B12E5D3` |
