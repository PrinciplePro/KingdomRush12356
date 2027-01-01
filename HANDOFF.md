# HANDOFF.md — Kingdom Rush tactical companion

**2026-12-31 working tree** · [Safety and contribution rules](AGENTS.md) · [Source and test index](CONTEXT_MAP.md#where-to-look)

## Start here

- The local branch was `main` at `a73e4f1` during this review. Hero activity and movement changes are in that commit. Leak alerts, air defense, tower geometry, the map and parallel-track warnings were present as **uncommitted** changes. Run `git status --short --branch` before continuing. A fresh checkout of that commit alone will lack these changes.
- Five files were still untracked. Keep [air.lua](adapters/love2d_common/air.lua) alongside `bridge_core.lua` and `tower_cards.lua`. The bridge loads `air.lua` at startup. Preserve `tests/test_air_defense.py`, `tests/test_leak_alerts.py`, `tests/test_tower_geometry.py` and `tests/test_partial_paths.py` with their matching implementation.
- **193 tests passed** across all three titles. A read-only KR1 Slot 3 check also reached the running game. [Verification](#verification) distinguishes that sample from the offline results and lists outstanding live checks.
- The next live check is to confirm that the client exposes the updated `inspect` description and to exercise a known partial-coverage case on a disposable Slot 3 run. No further scoring work is scheduled.

## What changed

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

Restart the game through Steam after Lua changes. Restart the MCP process after Python changes and refresh the client's tool list. Check that `inspect` mentions `partial_paths` and the bridge’s raw `get_state` includes `paths[].start_node` in battle. The bridge version `0.9.0` alone cannot identify these changes. The client seen during this review still had older tool help.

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

From the repository root, use the project environment. This review used Python 3.15.2 x64, MCP 2.4.1 and Pillow 13.0.0. The first command runs the full suite. The second ran 47 of those tests covering geometry, alerts, air defense and heroes. All 47 passed.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -B -m unittest tests.test_tower_geometry tests.test_partial_paths tests.test_leak_alerts tests.test_air_defense tests.test_hero_activity tests.test_hero_positions
```

- **Offline suite.** All 193 passed on 2026-12-31, including local LuaJIT fixtures for all three games, loopback protocol checks and the four-tool interface. `tests.test_batch3b.Batch3B.test_observe_bytes_l02_campaign` pins L02 wave-zero UTF-8 text without notes or overlay at 5,376 / 9,939 / 8,126 bytes for KR1/2/3.
- **Earlier geometry validation.** Complete centerlines matched native nodes in 13 stages. The separate P2-A check covered L01–L10 in each title. Of 2,563 center-covered tower/option and route combinations, 316 showed a bypass. All 398 holders across 124 paths matched the independent check. These counts measure geometry only. Local, ignored reports are `runs/geometry_01a2c9d9/verification.md` and `runs/p2a_01a2c9d9/verification.md`.
- **Snapshots.** The 19 reviewed files cover six responses per title (`idle`, `busy`, `card`, `writes`, `errors`, `tool_text`) and `mcp_tools.json`. Relative to each phase's starting working tree, P0–P1 changed nine files (`idle`, `busy` and `tool_text` for each game). P2-A changed only the `inspect` description in `mcp_tools.json`. Earlier changes also appear in `git diff` against HEAD.
- For future changes, [snapshots.py](tests/support/snapshots.py) writes candidates when `KR_SNAPSHOT_OUT` points to a fresh existing directory under the system temporary directory. Tests still compare against the reviewed files and truncate printed diffs at 80 lines. Review full files against the starting worktree, show the exact diff, get approval, copy only approved files, clear the variable and rerun.
- **Live read-only sample.** On 2026-12-31 a Slot 3 KR1 L03 bridge returned 318 and 264 center nodes with `start_node` 9 and 8. A paused same-epoch poll retained paths. Filtered T2 and T7 reads each returned three build cards with per-path coverage in local analysis. Neither sample triggered a parallel-track warning.
- **Still unverified live.** Positive parallel-track warnings, path omission during a moving poll, KR2/3 behavior on this revision and a complete gameplay write/restart cycle remain outside this read-only sample. Run [smoke_phase3.py](scripts/smoke_phase3.py) only in a prepared disposable KR3 Slot 3 battle. It places orders and restarts the level. Keep its default temporary output away from real gameplay notes. `smoke_phase1b.py` also writes and restarts. The older `smoke_phase1a.py` opts into wave peek and changes pause state.

## Save baselines

Historical Slot 1 checksums below are preserved for reference. This documentation review did not read or write save files. Local ignored backups are `backups\pre_phase1b_20261226_172538` (KR3) and `backups\pre_kr1_kr2_20261226_201332` (KR1 and KR2).

| Game | Protected save | Historical SHA-256 |
| --- | --- | --- |
| KR1 | `%APPDATA%\kingdom_rush\slot_1.lua` | `75F4FE87946FD3450E8CF75410AFFA77D6752F0DB2654C2EB1CCB681BFABB0C8` |
| KR2 | `%APPDATA%\kingdom_rush_frontiers\slot_1.lua` | `76C8324B38A31E3DBBCE852586FF4E30E5CFFB107E431D915EA1883ED15DE950` |
| KR3 | `%APPDATA%\kingdom_rush_origins\slot_1.lua` | `0970D9B6B666A1D95B0A17EC84168544F4183D72B9EE0C853168DB024B12E5D3` |
