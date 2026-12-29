# CONTEXT_MAP.md — Phase 0 Read-Only Reconnaissance

> Verified strictly via local read-only inspection on 2026-12-26. Zero files modified in game install or save directories.

---

## 0. Confirmed Target Title & Installed Inventory

- **Confirmed Starter Title**: **KR3 — Kingdom Rush Origins** (Steam AppID `816340`, build `24662341`, `kr3-desktop-6.4.46`, single-hero).
- *Update 2026-12-27*: KR1 and KR2 (Frontiers) are installed under `D:\SteamLibrary\steamapps\common\` and supported. The inventory below is the original 2026-12-26 snapshot. See `HANDOFF.md` for current scope.
- *Note*: At the time, KR2 (Frontiers) was not installed on this machine; KR3 shares the same Ironhide Love2D `all/` + `krX/` ECS architecture and serves as the single-hero template title.

| Title | Series ID | Steam AppID | Install Path | Engine |
| :--- | :---: | :---: | :--- | :--- |
| **Kingdom Rush Origins** *(confirmed starter)* | **KR3** (1 hero) | `816340` (build `24662341`) | `D:\SteamLibrary\steamapps\common\Kingdom Rush Origins` | LÖVE 0.10.2 / LuaJIT 2.0.4 (x64) |
| Kingdom Rush Vengeance | KR4 (1 hero) | `1367550` (build `22944017`) | `C:\Program Files (x86)\Steam\steamapps\common\Kingdom Rush Vengeance` | Native / non-Love2D |
| Kingdom Rush 5: Alliance TD | KR5 (2 heroes) | `2849080` (build `22337238`) | `C:\Program Files (x86)\Steam\steamapps\common\Kingdom Rush Alliance` | Love2D |
| *Kingdom Rush Frontiers* | *KR2 (1 hero)* | *Not installed* | *Not found in any Steam library (`C:`, `D:`, `E:`)* | — |

---

## 1. Engine & Packaging Fingerprint (`Kingdom Rush Origins`)

- **Binary**: `Kingdom Rush Origins.exe` (`511,454,539` bytes), **x64 PE**, fused LÖVE archive.
- **Runtime DLLs (all x64)**: `love.dll` (**LÖVE 0.10.2 "Super Toast"**), `lua51.dll` (**LuaJIT 2.0.4**, Lua 5.1 ABI), `SDL2.dll`, `steam_api.dll`, `khttps.dll`, `libcurl-x64.dll`, `OpenAL32.dll`, `mpg123.dll`.
- **Embedded ZIP**: `1,714` entries (`_assets/`: 1,375; `kr3/`: 184; `all/`: 63; `lib/`: 45; `kr3-desktop/`: 25; `all-desktop/`: 16; 6 root `.lua` files).
- **Lua Script Format**: **549 / 549 `.lua` files are unstripped LuaJIT 2.0.4 bytecode** (`\x1bLJ\x01`, flags `0x00`, `stripped=False`, **unencrypted**). Full chunk names, line info, local/upvalue names, and string constants are intact. LuaJIT seamlessly executes external plaintext `.lua` modules alongside internal bytecode.
- **Globals (`main_globals.lua`, `version.lua`)**: `KR_GAME = "kr3"`, `KR_TARGET = "desktop"`, `KR_PLATFORM = "win"`, `version.identity = "kingdom_rush_origins"`, `version.string = "kr3-desktop-6.4.46"`, `version.build = "RELEASE"` (so global `DEBUG == nil`).

---

## 2. Zero-Destructive Mounting & Local IPC Feasibility

### A. Native Release Hook (`-custom_script` + `LUA_PATH`) — 0 Bytes Touched in Game Dir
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
- `all/game.lua` (`init_debug`, L271–272 — recorded in Phase 0 as called unconditionally in `game:init()` and `game:restart()`): Calls `custom_script:game_init()`. *Unresolved*: `tests/test_kr1_kr2.py` models RELEASE builds as skipping this call. The bridge handles both, so keep the `restart_count` fallback.
- **Steam DRM Gotcha**: `all-desktop/platform_services_steam.lua` (`init`, P#3 & `restart_app_if_necessary`, P#35 L658–671) calls `SteamAPI_RestartAppIfNecessary(816340)` when `DEBUG == nil`. Direct CLI invocation outside Steam can trigger Steam relaunch and drop args.
  - **Confirmed Zero-Modification Windows Steam Launch**: Use `scripts/launch_kr3.cmd` via Steam Launch Options: `"D:\My Coding\KingdomRush12356\scripts\launch_kr3.cmd" %command%`. The wrapper sets `LUA_PATH=<repo>\adapters\kr3\?.lua;<repo>\adapters\love2d_common\?.lua;;` and forwards `%* -custom_script kr_ai_bridge -windowed` directly to the Steam-launched executable (preserving Steam context so `SteamAPI_RestartAppIfNecessary` does not bounce/drop args).
  - **Fallback**: `boot.lua` L204 mounts `%APPDATA%\Kingdom Rush Origins\` (`appendidentity=false`, distinct from save dir `kingdom_rush_origins`) before `require("main")`.

### B. Built-In IPC & JSON Runtime (No Extra DLLs Needed)
- **LuaSocket**: Embedded in `love.dll` (`socket.core`, `socket.lua`, `socket.tcp`, `socket.bind`, `socket.select`, `ltn12`). Fixed loopback bind `127.0.0.1:18770`, `setoption("reuseaddr", true)`, non-blocking `settimeout(0)` with per-client `\n` NDJSON buffering polled inside `custom_script:update(dt)`.
- **JSON**: Built into archive as `lib/json.lua` (`require("json")` exposing `.encode` / `.decode`).
- **FFI**: `luaopen_ffi` present in `lua51.dll` (unneeded for TCP/NDJSON, available if ever required).

---

## 3. Verified Read-Only State Map (Targeted Lua Symbols)

### A. Main Loop, Screen Gate & Pause Control
- **Live Singletons**: Globals `main` (`main.handler == director`), `director` (`all/director.lua`), `game` (`all/game.lua`); module singletons `require("storage")`, `require("path_db")`, `require("wave_db")`, `require("entity_db")`, `require("data.tower_menus_data")`.
- **Screen Gate** (`kr3-desktop/data/director_data.lua`, `all/director.lua` L704): `director.active_item.item_name` (`"game"` vs `"splash"`, `"slots"`, `"map"`, `"comic"`, `"credits"`, `"kr3_end"`).
- **Battle Running Gate**: `director.active_item == game and game.store ~= nil and game.store.game_outcome == nil`. Victory/defeat sets `store.game_outcome` and emits `game-victory` / `game-defeat` (`all/systems.lua` P#5 L145–328).
- **Pause / Step & ESC Menu Interaction** (`lib/klove/simulation.lua` L79–95; `all-desktop/game_gui.lua` L902–921, L3238–3284): `game.store.paused` (`boolean`) stops `simulation:do_tick()`; `game.store.step = true` advances 1 tick. Native ESC checks `game.game_gui.pauseview.hidden` (not `store.paused`), so AI toggling `store.paused` does not break ESC; guard `set_paused(false)` with `PAUSE_MENU_OPEN` if `not pauseview.hidden`.

### B. Battle Basic State (`game.store`, verified in `all/systems.lua` P#3/P#5/P#8/P#9 & `game_gui.lua` P#173)
- Metadata: `level_idx`, `level_mode` (`GAME_MODE_CAMPAIGN`/`HEROIC`/`IRON`/`ENDLESS`), `level_difficulty`
- Economy & Progress: `lives`, `player_gold`, `player_score`, `gems_collected`
- Waves & Clock: `wave_group_number`, `wave_group_total`, `waves_finished`, `next_wave_group_ready`, `last_wave_ts`, `tick`, `tick_ts`, `tick_length`, `paused`, `game_outcome`
- Optional Wave Peek (`allow_wave_peek`): `wave_db:groups()`, `wave_db:get_group(i)`, `wave_db:groups_count()`, `wave_db:initial_gold()`, `wave_db:initial_lives()` (`all/wave_db.lua`).

### C. Map, Entities, Heroes & Abilities
- **Tower Holders & Towers** (`game.store.entities` where `e.tower ~= nil`):
  - Core fields: `e.id`, `e.template_name`, `e.pos.{x,y}`, `e.tower.{holder_id, type, level, name, price, spent, refund_factor, can_be_sold, default_rally_pos, damage_factor, flip_x}`, `e.tower_holder` (present on empty/blocked slots, e.g., `blocked`, `unblock_price`), `e.barrack` (`rally_pos`, `rally_range`, `soldiers`, `max_soldiers`), `e.powers[k]` (`level`, `max_level`, `price_base`, `price_inc`, `changed`), `e.attacks`.
  - **Dynamic Legal Options** (`TowerMenu.show`, `all-desktop/game_gui.lua` L5149–5253): Look up `tower_menus_data[e.tower.type][e.tower.level]`, filter out `action == "tw_upgrade"` entries whose `action_arg` is in `game.store.locked_towers`, check `can_be_sold` for `tw_sell`, and check `e.powers[k]` levels/prices.
- **Paths & Waypoints** (`all/path_db.lua`): `path_db.paths`, `path_db:is_path_active(pi)`, `path_db:get_start_node(pi)`, `path_db:get_end_node(pi)`, `path_db:node_pos(pi, spi, ni)`, `path_db:nodes_to_goal(e.nav_path)`, `path_db:nodes_from_start(e.nav_path)`, `path_db:valid_node_nearby(x, y, factor, flags)`.
- **Enemies** (`e.enemy ~= nil`): `e.id`, `e.template_name`, `e.pos.{x,y}`, `e.health.{hp, hp_max, dead, armor, magic_armor, raw_armor, raw_magic_armor, immune_to}`, `e.nav_path.{pi, spi, ni, dir}`, `e.motion.{speed, max_speed}`, `e.vis.flags` (`F_FLYING` etc.), plus `path_db:nodes_to_goal(e.nav_path)`.
- **Heroes (`heroes: [...]`)**: `game.game_gui:list_heroes()` (`all-desktop/game_gui.lua` L1042–1058) and `game.store.main_hero`: `e.id`, `e.template_name`, `e.pos`, `e.health`, `e.hero.{level, xp, skills}`, `e.nav_rally.{pos, center}`.
- **Abilities (`abilities: [...]`)** (`all-desktop/game_gui.lua` L1878–2103 & L4961–5095):
  - `game_gui.power_1` (Thunderbolt, `target_mode="point"`), `game_gui.power_2` (Reinforcements, `target_mode="point"`), `game_gui.power_3` (KR3 Hero Spell / Ultimate, `target_mode="point"` or `"point_or_global"` if `can_fire_fn == nil`).
  - Status fields: `mode` (`"ready"`/`"cooldown"`/`"locked"`/`"selected"`/`"default"`), `:is_disabled()`, `start_ts`, `cooldown_time`, plus `usable` / `unusable_reason` (`HERO_ABSENT` / `HERO_DEAD` / `ABILITY_LOCKED` / `ABILITY_COOLDOWN` / `ABILITY_DISABLED`).
- **Stage 1 vs Stage 2 Unlocks** (`kr3/data/levels/level01.lua`, `level01_data.lua`, `level02_data.lua`, verified live on Stage 1 Campaign):
  - Stage 1 Campaign allows L2 tower upgrades (`tower_barrack_2` verified live), uses `manual_hero_insertion` (Eridan spawns at Wave 5), unlocks `power_2` at Wave 2, `power_1` at Wave 3, and `power_3` at Wave 6.
  - Stage 2 Campaign has no tutorial script: Eridan, `power_1/2/3`, and L2 tower upgrades are all available at Wave 0.
- **Wave Ready & Build Animation Quirks** (`all/systems.lua` P#8 L447; `all/templates.lua` L869–882; `all/scripts.lua` P#42):
  - `store.next_wave_group_ready` stores the next wave group **table** (`group_idx`, `interval`, `waves`) when ready, `nil` when not. Early-call bounty: `0` on Wave 1 (`group_idx == 1` / `wave_group_number == 0`), else `ceil(round(max(0, interval/FPS - (tick_ts - last_wave_ts))) * early_wave_reward_per_second * endless_factor)` (`FPS = 30`, `early_wave_reward_per_second = 1` across KR1/KR2/KR3). Encyclopedia seen-mask lives in `store.seen[template_name]` (`slot.seen`); Iron mode (`GAME_MODE_IRON = 3`) hides exact enemy counts (`all/gui_utils.lua` P#8).
  - Building on an empty `tower_holder` spawns a `tower_build_*` (`type="build_animation"`, `build_duration=0.8s`) that deducts gold immediately on tick 1 and replaces itself with the completed L1 tower after 0.8s sim time.
  - Calling `game.simulation:do_tick()` up to 2 ticks settles `tower_upgrade` (tick 1: mutate/deduct/queue, tick 2: flush `pending_inserts`/`pending_removals`) while keeping `store.paused == true` (zero auto-pause misfire).
- **Batch 1 Verified KR1/KR2/KR3 Combat & Tower Internals** (empirically verified against all 3 fused `.exe` bytecodes):
  - **No Double-Slow**: `mod_slow` (`all/scripts.lua` P#122 L4983) directly multiplies `target.motion.max_speed = target.motion.max_speed * this.slow.factor` (and divides on remove). Thus `e.motion.max_speed` is ALREADY the live slowed speed; `effective_speed` equals `0` when blocked (`#e.enemy.blockers > 0` with live blocker) or stunned (`e.unit.is_stunned == true`, incremented via `e.unit.stun_count`), otherwise raw `e.motion.max_speed`.
  - **Enemy Tags & Immunities** (`all/constants.lua` L106–237; `kr2/game_scripts.lua` P#196): `F_BOSS=32`, `F_MINIBOSS=64`, `F_FLYING=128`, stealth sets `F_RANGED=2` in `e.vis.bans`, ranged attacks live in `e.ranged.attacks`, and immunities span both `e.health.immune_to` (`DAMAGE_*`) and `e.vis.bans` (`F_INSTAKILL`/`F_POISON`/`F_POLYMORPH`/`F_STUN`/`F_TELEPORT`/`F_FREEZE`/`F_BLOCK`).
  - **Barrack Respawn & Summoner Rally Gating**: Dead soldier respawn remaining is `max(0, (s.health.delete_after or (s.health.death_ts + s.health.dead_lifetime)) - store.tick_ts)` (`all/systems.lua` P#30 L1133). KR2 `mecha` spawns `soldier_mecha` immediately on build (`can_rally=true`, `total=1`); KR1 `sorcerer` (`elemental`), KR2 `necromancer` (`rider`), KR2 `frankenstein` (`frankie`), and KR3 `druid` (`nature`) require summon power `level > 0` before rallying; mercenary camps (`tw_buy_soldier`) require `#soldiers > 0`.
  - **Refund & Path Activation**: Refund equals `spent` on Wave 0 (`wave_group_number == 0`), else `round(spent * refund_factor)` (`all/systems.lua` P#17 L719). `path_db:activate_path` (`all/path_db.lua` P#24–26) emits no signal, so dynamic mid-battle road unlocks are detected by diffing `path_db:is_path_active(pi)`.
- **Batch 2 Verified KR1/KR2/KR3 Boss, Interactable, Special Tower & Hero Internals** (empirically verified against all 3 fused `.exe` bytecodes; `game_gui.lua`, `systems.lua`, `scripts.lua`, `script_utils.lua`, `game.lua` SHA256-identical across KR1/KR2/KR3 `6.4.46`):
  - **Built-Tower Blocking (`all/script_utils.lua` P#27–28, `game_gui.lua` P#278 L4927)**: `SU.tower_block_inc(tower)` increments `tower.tower.block_count`, sets `tower.tower.blocked = true`, and disables `tower.ui.can_click = false`. Click-to-unblock modifiers exist in KR1 (`mod_jt_tower` P#136, `mod_veznan_tower` P#150) and register via `SU.ui_click_proxy_add(tower, mod)` into `tower.ui.click_proxies`. Note: `mod_veznan_tower` removes itself from `click_proxies` on `click_time` expiry without clearing `ui.can_click`, so click eligibility MUST check both `ui.can_click == true` and membership in `tower.ui.click_proxies`; `mod_jt_tower` yields right after consuming `ui.clicked` before its loop-exit check on the next tick. All other KR1/KR2/KR3 tower blockers (`mod_tower_block`, KR1 `mod_blackburn_tower`, KR2 `efreeti_sandblock_tower`/Leviathan tentacle, KR3 Malicia/Mactans/Baj'Nimen/Banshee) are timed-only (`modifier.ts` + `modifier.duration`, not clickable).
  - **Boss Tower Destruction (`all/scripts.lua` P#130, `all/systems.lua` P#17 L713–752)**: `mod_tower_remove` (KR2 Umbra `umbra_tower_remove`, KR3 Spider Queen `mod_eb_spider_tower_remove`) sets `tower.tower.destroy = true`, which `tower_upgrade` handles and emits `signal.emit("tower-removed", old_tower, new_holder)`. Filter strictly on `old_tower.tower.destroy == true and old_tower.tower.sell ~= true` to separate boss destruction from player `sell_tower`.
  - **Generic Tactical Clickables (`game_gui.lua` P#279 L5076–5086)**: Front-door click checks `e.ui.can_click` and sets `e.ui.clicked = true`. Verified tactical targets: KR1 click-unblock modifiers (`tower_unblock`), KR3 `enemy_mactans` (`ui.can_click`, no `enemy` or `health` component) & KR1 dying `eb_jt` (`boss_interrupt`), KR1 `enemy_sheep` (`click_enemy`), KR3 plants (`plant_magic_blossom`, `plant_poison_pumpkin`, `paralyzing_tree`) & `crystal_arcane` (`map_mechanic`; note `crystal_unstable` has no `ui` component and auto-triggers), KR2 `button_steal_dragon_gold` (ready when `not already_stolen` and `dragon.can_steal_gold ~= false`) & L11 `indiana_puzzle_button_a/b/c` during their clickable window. Cosmetic decals carry `delayed_play` / `click_play` and are excluded.
  - **Heroes, Durax Clones, Special Modes, Cutscenes & Multi-Page Popups**:
    - `game_gui:list_heroes()` (`game_gui.lua` P#53 L1045) misses runtime-spawned clones like KR3 `hero_durax_clone` (`e.clone = {ts, duration}`, `kr3/game_templates.lua` L5888), so hero enumeration unions `list_heroes()` with `store.entities` (`e.hero ~= nil`), sorting primary heroes before clones and skipping `hero_died` auto-pause on clone expiry.
    - Hero revive countdown derives from `h.health.delete_after` (or `death_ts + dead_lifetime`) vs `store.tick_ts` (`all/systems.lua` P#30 L1133), with fallback to `game_gui.heroes[i].death_start_ts` vs `store.ts` (`game_gui.lua` P#110 L1828). Active hero skills map via `timed_attacks.list` / special `melee.attacks` / `ranged.attacks` (`xp_from_skill`, `animation`, `ts`, `cooldown`).
    - Special mode metadata (`all/systems.lua` P#3 L100–103): `store.level.max_upgrade_level`, `store.level.locked_towers`, and `store.level.locked_hero` (`hero_enabled`).
    - Boss cutscenes (`hide-gui`, `game_gui.lua` P#80–81 L1336–1375) set `game_gui.manual_gui_hide = true` while simulation ticks advance; multi-page notifications (`game_gui.lua` P#227–232 L4384–4484) chain via `notiview.show_next`, which clearing before `notiview:hide()` dismisses cleanly in one call.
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
  - **Real-Time Hero Combat/Idle State** (`all/script_utils.lua` `y_hero_walk_waypoints`, `soldier_idle`, `soldier_regen`, `y_soldier_do_ranged_attack`): `moving` is signaled by `nav_rally.new`, `#nav_grid.waypoints > 0`, or (without live target) `motion.arrived == false` / walk animation; `engaged` is signaled by live `soldier.target_id`, active combat animation, recent `a.ts` fire timestamp capped at `<= min(cd+0.35, 2.5s)` for basic attacks and `<= min(cd, 1.2s)` for long-CD skills (preventing 15–30s cooldowns from masking `idle`), or recent `regen.last_hit_ts <= 2s`; `healing` holds when `hp < hp_max` with active `regen` past `last_hit_standoff_time`; otherwise `idle`.

---

### D. Batch 3B evidence in the KR1–3 Steam archives

- `inspect(target="tower")` and Batch 3C power purchase preflight request `tower_details`. The shared `tower_cards.lua` follows filtered `data.tower_menus_data` options through `entity_db.entities`, soldiers, projectiles, payloads and modifiers. `utils.predict_damage` L1147–1148 halves armor for explosion and electrical damage. KR3 burst arrows have a physical hit and magical payload. Rank clocks use each title's `game_scripts.lua`, including KR2 L3225–3235 and KR3 L292–300. Localized prose can differ from script values.
- In `vis.bans`, bit 0x01000000 means thorn / twister / raggify in KR1 / KR2 / KR3. `script_utils.unit_dodges` L138 checks `dodge.ranged`. The session builds `inspect(target="enemies")` from current-run board sightings, including intermediate execute polls. Future spawns and notes never seed this index.
- Rally fire uses the attack ellipse at `pos + tower.range_offset`. KR2 mech fire originates at the deployed soldier (L2238). KR3 Bastion uses `default_rally_pos` (L1607, L1626). Hero offsets walk actual nodes and shorten under `NF_RALLY` and grid checks.
- `path_db.nodes_to_goal` L232–251 follows `path_end_node` and `path_connections`. KR3 L13 follows 1 → 4 → 5. ETA excludes portal jumps and accounts for tunnel transit when present (`all/scripts.lua` L4029–4103, L5462). See `tests/test_batch3b.py` for native levels, first-purchase coroutines, latch boundaries and payload baselines.

### E. Batch 3C observation limits and attribution

- `bridge_core.lua` reports live `e.health` and `nav_path.pi`. Python marks stats as observed and moves varying values into `observed_ranges`. Each ID counts once under its first observed wave and path. `called_early` records a signal. Polls cannot prove spawn wave or capture every spawn. A partial window never replaces a closed one.
- `mechanics` records wave-zero locks, the first observed absence of a previously locked tower, map interactions and observed special tower prices. Cold cards supply repair, hire and paid attack details. No wave preview feeds these records.
- `diagnostics` references simulation ticks and, where relevant, event sequences and zero-based action or decision indices. The pre-loss window checks the last five prior actions within 5 s. First cooldown evidence requires settled rank 1, an explicit `first_full_cooldown` and elapsed time below the card's rank-one cooldown.
- Actual rallies use the same attack ellipses as candidates. XP stalls come from the bridge. Ready abilities and nondecreasing gold of at least 100 use the longest sampled combat window of at least 12 s, with gaps up to 1 s. Cast and spending receipts interrupt the corresponding windows. These observations establish timing and geometry only.

### F. Positioning evidence at a pause

- `tests/test_positioning.py` exercises `script_utils.can_range_soldier(store, enemy, unit)` in all three VMs. KR1's shadow archer has a 50–145 range and Alleria has a 45–150 basic ranged attack. Their firing distances come from the active attacks. The adapter checks actual soldiers individually before proposing a change for their whole squad.
- The KR1 test runs `y_enemy_range_attacks`, `create_bullet_damage` and `systems.health:on_update`. The arrow has a `target_id` and can lack a `source_id`. A recent attack timestamp (3 s), recent `regen.last_hit_ts` (2 s) and current target eligibility indicate exposure. They cannot prove who inflicted damage. These checks add no pause event.

### G. Enemy immunity evidence and visibility (desktop 6.4.46)

- `all/utils.lua` L1328–1332 checks `vis.bans` for targeting. `all/systems.lua` L1035–1038 checks `health.immune_to` for damage. For an observed entity only, intersect each live mask with its own template mask before decoding names. Use bits shared across the template's `vis.bans_*` phases. A birth mask of `F_ALL` alone gives no evidence. KR2 Umbra pieces switch to `bans_walking` at `kr2/game_scripts.lua` L9123. KR2 Tremors switch below/above ground at L75/95. KR3 Bandersnatches switch rolling/standing at `kr3/game_scripts.lua` L9117/9157/9172.
- `all/scripts.lua` L5350–5406 sets `F_ALL` during teleport and also stuns the target. L5567 masks the outgoing polymorph target. KR1 thorns add one bit (`kr1/game_scripts.lua` L7527–7533). KR3 time lapse sets `F_ALL` (L14733–14764) and raggification changes one bit (L15277/15333). KR2 Blacksurge temporarily changes both masks (L1548–1549/1593–1594). The KR2 twister itself checks targeting at L3939 and switches death/clickability during pickup and release at L3956–3965/3987–3988.
- A ranged ban alone gives `ranged_untargetable`. KR2 Nightscale's hide mask and the active Xerxes invisibility modifier provide separate evidence for `stealth` (`kr2/game_scripts.lua` L951–972, L7545–7580). `tests/test_enemy_immunities.py` runs the native modifiers, phase changes and recovery. Real Bloodshell and Scourger Banshee masks are positive controls.

### H. Sunray and Neptune point orders

- KR1 `data/levels/level09_data.lua` L779–790 places Sunray at T71. `data/tower_menus_data.lua` L539–561 offers `upgrade_power(ray)` and `tw_point`. `game_templates.lua` L1569–1575, L1605–1614 and L6939–6947 define four 100-gold ranks, the attack and the true-damage ray with a disintegration flag. The menu level stays at 1. Ray cooldown is 19/16/13/10 s.
- `kr1/game_scripts.lua` L924–930 checks a living, ranged-targetable enemy. `all/utils.lua` L881–914 tests the offset click rectangle. L975–994 of the KR1 script selects again by coordinates with a broader filter. Only return centers that resolve to the same entity in both selections. A point is valid at observation time and can go stale as the simulation advances.
- KR1 L942–972 resets the clock when the rank changes. The prior `allowed` flag can persist during `ready_start`. KR1 L980–994 and `kr2/game_scripts.lua` L3631–3675 consume coordinates and reset the clock before clearing `allowed`. Both paths check pending coordinates and the native timer. Only Sunray requires the enemy callback and readiness animation. Neptune accepts ground points. See `tests/test_sunray.py` for native coroutine and animation checks.

## 4. Verified Native "Front-Door" Write Entrypoints & Restart

Only numeric `active_slot_idx == 3` permits gameplay writes, including `set_paused`, `configure_auto_pause` and deferred restart. The session checks before `act` and `execute`. The shared Lua guard enforces the rule at execution time. Read queries remain available on all slots.

`get_events` pages carry a battle `event_epoch`. The session drains 200 rows per page and acknowledges the last received sequence after recording. Explicit replays never acknowledge. The 4096-entry ring retains 256 recent rows after confirmation. Overflow of unconfirmed rows increments the per-battle `dropped_events` counter.

| Action | Native Entrypoint / Mutation | Verified Source |
| :--- | :--- | :--- |
| **Build / Upgrade / Unblock Tower** | Validate against `tower_menus_data` + `locked_towers` + `player_gold >= price`, then set `e.tower.upgrade_to = template_name` + emit `tower-built`; `tower_upgrade` system spawns tower, deducts gold, updates `spent`. | `game_gui.lua` P#294 L5513; `systems.lua` P#17 L767–812 |
| **Buy Tower Skill** | Validate `p = e.powers[name]`, `p.level < p.max_level`, `cost = (p.level == 0 and p.price_base or p.price_inc)`, `player_gold >= cost`; increment `p.level`, set `p.changed = true`, deduct `cost`, add to `e.tower.spent`, emit `tower-power-upgraded`. | `game_gui.lua` P#294 L5517–5556 |
| **Sell Tower** | Require both `e.tower.can_be_sold` and `tw_sell` in the current menu before quoting a refund or setting `e.tower.sell = true`. | `game_gui.lua` L5165–5213, L5560–5562 and `systems.lua` L713–765 |
| **Set Barracks Rally** | Validate `is_inside_ellipse` (`rally_range`) + `path_db:valid_node_nearby` / terrain; set `e.barrack.rally_pos = v(wx, wy)` and `e.barrack.rally_new = true`. | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_TOWER`) |
| **Move Hero** | Validate destination via `nav_grid` / `valid_terrains_dest` / `find_waypoints`; set `hero.nav_rally.pos`, `.center`, `.new = true`. Supports `(x, y)` or optional `near_tower="T#"` (resolves built barrack `rally_pos`, else `default_rally_pos`, else nearest legal walkable road node inside tower coverage, with `hero_id` support for clones). | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_HERO`) |
| **Cast Ability (1/2/3)** | Check readiness and target before `fire`. Only a real power 1 cast outside a valid path may call `level:fn_can_power(store, mode, point)`. KR3 L17 Malik can set `got_thunder` during validation. | `game_gui.lua` L5025–5031, KR1 L08/10/12 and KR3 `game_scripts.lua` L20060–20067 |
| **Call Next Wave Early** | Validate `store.next_wave_group_ready` & not `waves_finished`; set `store.send_next_wave = true`. | `game_gui.lua` P#153 L2429, P#310 L6135; `systems.lua` P#8 |
| **Click Tactical Entity (`click_entity`)** | Validate against strict tactical allowlist + `e.ui.can_click == true` (+ `tower.ui.click_proxies` membership for unblock modifiers); set `e.ui.clicked = true` and pulse 1–2 ticks per click (`clicks=1..10`) with auto-pause shielded and early stop. | `game_gui.lua` P#279 L5076–5086; `kr1/game_scripts.lua` P#136/150; `kr2/game_scripts.lua` P#151; `kr3/game_scripts.lua` P#299/490/493/504 |
| **Buy Special Tower Soldier (`tw_buy_soldier`)** | Check menu, capacity, gold and `unit_bought`. While the door opens, `settled=false` indicates a pending order. The native script charges gold and registers the unit before clearing `unit_bought`. | `game_gui.lua` P#289, `all/scripts.lua` L1883–1904 |
| **Buy Special Tower Attack (`tw_buy_attack`)** | KR2 camp charges 25/45/60 gold. Only `new_pos` stays pending, since `arg` survives. The KR3 dragon consumes `arg` and updates `ui.can_select` on the next tick. | `game_gui.lua` P#279/294, KR2 `game_scripts.lua` L4920–4932, KR3 L19297–19309 |
| **Fire Point Tower (`tw_point`)** | Validate the menu, unblocked state, `allowed`, empty `new_pos`, cooldown and native selection rules in §3H. Write `user_selection.in_progress = false` and `user_selection.new_pos = v(wx, wy)`. | `game_gui.lua` P#279/301 |
| **Dismiss Notification (Single/Multi-Page)** | Clear `game_gui.notiview.show_next = nil` (prevents multi-page `TUTORIAL_1 -> TUTORIAL_2` re-open loop) and call `game_gui.notiview:hide()`. | `game_gui.lua` P#227–232 L4384–4484 |
| **Restart Level** | Call `game_gui:restart_game()` (stops/resumes audio, emits `game-restart`, calls `game:restart()` -> `custom_script:game_init()`). *Note: saves hero XP to active slot if not ephemeral, hence Slot 3 guard is mandatory.* | `game_gui.lua` P#85 L1412–1423; `game.lua` P#6 L187–208 |

---

## 5. Save Paths & Local Python / MCP Baseline

- **Save Directory**: `C:\Users\Admin\AppData\Roaming\kingdom_rush_origins\`
  - Existing files: `global.lua` (114 B), `settings.lua` (351 B), **`slot_1.lua` (9,898 B — USER MAIN SAVE, DO NOT TOUCH)**, `steam_autocloud.vdf` (52 B, Steam Cloud synced via `C:\Program Files (x86)\Steam\userdata\848297112\816340\remotecache.vdf`).
  - `slot_2.lua` and `slot_3.lua` do not exist yet -> **reserve Slot 3 (`slot_3.lua`) for AI/dev**.
  - Serialization: Plain Lua tables (`klua.persistence`, `all/storage_io_generic.lua`). Never write custom keys into save files.
- **Python Baseline**:
  - `py -0p` -> **`Python 3.15.2` x64** (`C:\Users\Admin\AppData\Local\Python\pythoncore-3.15-64\python.exe`, `pip 26.2.2`).
  - Bare `python` resolves to broken `WindowsApps\python.exe` stub -> strictly forbidden.
  - Global site-packages has `mcp 1.30.0` (`FastMCP` only).
  - **PyPI `mcp` 2.x Compatibility Verified**: `mcp==2.4.1` (`mcp-2.4.1-py3-none-any.whl`, `requires_python >= 3.11`) + native `cp315-win_amd64` / `cp315-abi3` wheels verified available for `pydantic-core==2.50.5` and `cryptography==51.0.1`. Phase 1A will create `py -m venv .venv` and install `mcp>=2.0,<3` (`MCPServer`) inside `.venv`.
- **Git Repo**: `D:\My Coding\KingdomRush12356` already initialized (`main...origin/main`, HEAD `1c15d2e Initial commit`).
