"""Repository files and the locally installed games. Game files are only ever read."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMON_DIR = REPO_ROOT / "adapters" / "love2d_common"
STEAM_COMMON = Path(r"D:\SteamLibrary\steamapps\common")

KR1_LUA_DLL = STEAM_COMMON / "Kingdom Rush" / "lua51.dll"
KR1_EXE = STEAM_COMMON / "Kingdom Rush" / "Kingdom Rush.exe"
KR1_ADAPTER = REPO_ROOT / "adapters" / "kr1" / "kr_ai_bridge.lua"
KR1_LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr1.cmd"

KR2_LUA_DLL = STEAM_COMMON / "Kingdom Rush Frontiers" / "lua51.dll"
KR2_EXE = STEAM_COMMON / "Kingdom Rush Frontiers" / "Kingdom Rush Frontiers.exe"
KR2_ADAPTER = REPO_ROOT / "adapters" / "kr2" / "kr_ai_bridge.lua"
KR2_LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr2.cmd"

KR3_LUA_DLL = STEAM_COMMON / "Kingdom Rush Origins" / "lua51.dll"
KR3_EXE = STEAM_COMMON / "Kingdom Rush Origins" / "Kingdom Rush Origins.exe"
KR3_ADAPTER = REPO_ROOT / "adapters" / "kr3" / "kr_ai_bridge.lua"
KR3_LAUNCH_CMD = REPO_ROOT / "scripts" / "launch_kr3.cmd"
