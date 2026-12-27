# CONTEXT_MAP.md — Phase 0 Read-Only Reconnaissance

> Verified strictly via local read-only inspection on 2026-12-26. Zero files modified in game install or save directories.

---

## 0. Confirmed Target Title & Installed Inventory

- **Confirmed Starter Title**: **KR3 — Kingdom Rush Origins** (Steam AppID `816340`, build `24662341`, `kr3-desktop-6.4.46`, single-hero).
- *Note*: KR2 (Frontiers) is not installed on this machine; KR3 shares the same Ironhide Love2D `all/` + `krX/` ECS architecture and serves as the single-hero template title.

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
- `all/game.lua` (`init_debug`, L271–272 — called unconditionally in `game:init()` and `game:restart()`): Calls `custom_script:game_init()`.
- **Steam DRM Gotcha**: `all-desktop/platform_services_steam.lua` (`init`, P#3 & `restart_app_if_necessary`, P#35 L658–671) calls `SteamAPI_RestartAppIfNecessary(816340)` when `DEBUG == nil`. Direct CLI invocation outside Steam can trigger Steam relaunch and drop args.
  - **Confirmed Zero-Modification Windows Steam Launch**: Use `scripts/launch_kr3.cmd` via Steam Launch Options: `"D:\My Coding\KingdomRush12356\scripts\launch_kr3.cmd" %command%`. The wrapper sets `LUA_PATH=<repo>\adapters\kr3\?.lua;;` and forwards `%* -custom_script kr_ai_bridge -windowed` directly to the Steam-launched executable (preserving Steam context so `SteamAPI_RestartAppIfNecessary` does not bounce/drop args).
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

---

## 4. Verified Native "Front-Door" Write Entrypoints & Restart

All actions validate battle gate, slot guard (`active_slot_idx ~= 1`), economy/cooldown/terrain legality, then invoke the exact native engine flow:

| Action | Native Entrypoint / Mutation | Verified Source |
| :--- | :--- | :--- |
| **Build / Upgrade / Unblock Tower** | Validate against `tower_menus_data` + `locked_towers` + `player_gold >= price`, then set `e.tower.upgrade_to = template_name` + emit `tower-built`; `tower_upgrade` system spawns tower, deducts gold, updates `spent`. | `game_gui.lua` P#294 L5513; `systems.lua` P#17 L767–812 |
| **Buy Tower Skill** | Validate `p = e.powers[name]`, `p.level < p.max_level`, `cost = (p.level == 0 and p.price_base or p.price_inc)`, `player_gold >= cost`; increment `p.level`, set `p.changed = true`, deduct `cost`, add to `e.tower.spent`, emit `tower-power-upgraded`. | `game_gui.lua` P#294 L5517–5556 |
| **Sell Tower** | Validate `e.tower.can_be_sold`, set `e.tower.sell = true`; `tower_upgrade` system refunds gold & restores `tower_holder`. | `game_gui.lua` P#294 L5560–5562; `systems.lua` P#17 L713–765 |
| **Set Barracks Rally** | Validate `is_inside_ellipse` (`rally_range`) + `path_db:valid_node_nearby` / terrain; set `e.barrack.rally_pos = v(wx, wy)` and `e.barrack.rally_new = true`. | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_TOWER`) |
| **Move Hero** | Validate destination via `nav_grid` / `valid_terrains_dest` / `find_waypoints`; set `hero.nav_rally.pos`, `.center`, `.new = true`. | `game_gui.lua` P#279 L4961–5095 (`GUI_MODE_RALLY_HERO`) |
| **Cast Ability (1/2/3)** | Validate button ready (`mode ~= "cooldown"` / `"locked"` / not blocked) & terrain/target (`fn_can_power` / `cell_is` / `can_fire_fn`); call `power_1:fire(wx, wy)`, `power_2:fire(wx, wy)`, or `power_3:fire(wx, wy)`. | `game_gui.lua` P#122/124/126 L2003–2103 & P#279 |
| **Call Next Wave Early** | Validate `store.next_wave_group_ready` & not `waves_finished`; set `store.send_next_wave = true`. | `game_gui.lua` P#153 L2429, P#310 L6135; `systems.lua` P#8 |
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
