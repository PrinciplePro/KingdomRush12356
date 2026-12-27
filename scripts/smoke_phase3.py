"""Phase 3 end-to-end live smoke verification via the 4-tool MCPServer on disposable Slot 3.

Verifies:
1. Live KR3 bridge has the state and event fields the session needs, on disposable Slot 3 (Slot 1 SHA256
   untouched before & after).
2. Exact 4-tool MCP surface (`observe`, `inspect`, `act`, `execute`) — zero engine backdoors.
3. Multimodal `observe(include_map=True)` returns native `ImageContent` (`image/png`, <=1024px)
   with zero Base64 leaked into JSON text, and writes `<data_dir>/latest_overlay.png`.
4. `inspect` topology / notes / blind-mode `WAVE_PEEK_DISABLED` gate.
5. `act` semantic allowlist (`DISALLOWED_COMMAND`), paused batch build, Fail-Fast error handling,
   and adaptive live `move_hero` / `cast_ability` verification (positive branch on Stage 2+ or guard on Stage 1 Wave 0).
6. `execute` auto-pause advancing simulation time + returning fresh `observe` digest + events directly.
7. `act([{"cmd": "restart_level"}])` persists blackbox run & dimension-isolated stage notes into `--data-dir`
   and cleanly resets the battle on the same TCP connection.

Usage:
    .venv\\Scripts\\python.exe scripts\\smoke_phase3.py

Output goes to a new temporary directory. Pass --data-dir only to keep it elsewhere. The restart step
counts an attempt in the stage note there, so never point it at the real play sandbox.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image as PILImage

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_bridge.server import create_server
from scripts.smoke_checks import require_fields, require_slot3
from tactics.bridge_client import DEFAULT_HOST, DEFAULT_PORT, KRBridgeClient

SLOT_1_PATH = Path(os.environ.get("APPDATA", "")) / "kingdom_rush_origins" / "slot_1.lua"


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def _parse_json_content(result: Any) -> dict[str, Any]:
    if not result.content or result.content[0].type != "text":
        raise AssertionError(f"Expected leading TextContent, got: {result.content!r}")
    return json.loads(result.content[0].text)


def _iter_valid_road_points(topo_payload: dict[str, Any], state_towers: list[dict[str, Any]]) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    seen: set[tuple[float, float]] = set()
    towers_topo = (topo_payload.get("topology") or {}).get("towers") or {}
    for td in towers_topo.values():
        for c in td.get("rally_candidates") or []:
            pt = (float(c["x"]), float(c["y"]))
            if pt not in seen:
                seen.add(pt)
                pts.append(pt)
    for t in state_towers:
        for c in t.get("rally_candidates") or []:
            pt = (float(c["x"]), float(c["y"]))
            if pt not in seen:
                seen.add(pt)
                pts.append(pt)
    return pts


async def run_smoke_async(host: str, port: int, data_dir: Path, check_slot1_hash: bool = True) -> dict[str, Any]:
    hash_before = sha256_file(SLOT_1_PATH) if check_slot1_hash else None
    summary: dict[str, Any] = {
        "host": host,
        "port": port,
        "data_dir": str(data_dir),
        "slot_1_hash_before": hash_before,
        "steps": {},
    }

    # 1. Pre-flight ping & Slot 1 hard safety check
    with KRBridgeClient(host=host, port=port, timeout=5.0) as probe:
        pong = probe.ping()
        if pong.get("game") != "kr3":
            raise AssertionError(f"Expected game='kr3', got {pong.get('game')!r}")
        require_slot3(pong)
        if pong.get("screen") != "game":
            raise AssertionError(
                f"Enter a battle on Slot 3 before running smoke_phase3 (current screen={pong.get('screen')!r})."
            )
        state = probe.get_state()
        require_fields(pong, state, "get_state", "battle", "towers", "abilities", "paths", "event_seq", "event_epoch")
        events = probe.get_events(limit=0, event_epoch=state["event_epoch"])
        require_fields(pong, events, "get_events", "last_seq", "event_epoch")
    summary["ping"] = pong

    mcp, sess = create_server(host=host, port=port, data_dir=data_dir)
    try:
        # 2. Exact 4-tool surface check
        tools = await mcp.list_tools()
        tool_names = sorted(t.name for t in tools)
        if tool_names != ["act", "execute", "inspect", "observe"]:
            raise AssertionError(f"Unexpected MCP tool surface: {tool_names}")
        summary["mcp_tools"] = tool_names

        # 3. Multimodal observe(include_map=True)
        obs_res = await mcp.call_tool("observe", {"include_map": True})
        if obs_res.is_error:
            raise AssertionError(f"observe(include_map=True) failed: {obs_res.content}")
        if len(obs_res.content) != 2 or obs_res.content[1].type != "image":
            raise AssertionError(f"Expected [TextContent, ImageContent], got {[c.type for c in obs_res.content]}")
        if obs_res.content[1].mime_type != "image/png":
            raise AssertionError(f"Unexpected ImageContent mime_type: {obs_res.content[1].mime_type}")
        if "iVBOR" in obs_res.content[0].text or "data:image" in obs_res.content[0].text:
            raise AssertionError("Base64 image data leaked into JSON TextContent!")
        obs = _parse_json_content(obs_res)
        overlay_path = Path(obs["overlay"]["path"])
        if not overlay_path.is_file():
            raise AssertionError(f"Overlay file not saved at {overlay_path}")
        with PILImage.open(overlay_path) as im:
            ow, oh = im.size
            if max(ow, oh) > 1024:
                raise AssertionError(f"Overlay exceeds 1024px max side: {ow}x{oh}")
        summary["steps"]["observe_multimodal"] = {
            "level_idx": obs["battle"]["level_idx"],
            "wave": obs["battle"]["wave"],
            "gold": obs["battle"]["gold"],
            "lives": obs["battle"]["lives"],
            "choke_slots": obs["choke_slots"],
            "overlay_path": str(overlay_path),
            "overlay_size": [ow, oh],
            "native_image_content": True,
        }

        # 4. inspect(): topology, notes, and blind wave-peek guard
        topo_res = await mcp.call_tool("inspect", {"target": "topology"})
        if topo_res.is_error:
            raise AssertionError(f"inspect(topology) failed: {topo_res.content}")
        topo = _parse_json_content(topo_res)

        waves_blocked = await mcp.call_tool("inspect", {"target": "waves", "allow_wave_peek": False})
        if not waves_blocked.is_error:
            raise AssertionError("Expected inspect(waves, allow_wave_peek=False) to fail!")
        wb_err = _parse_json_content(waves_blocked)["error"]
        if wb_err.get("code") != "WAVE_PEEK_DISABLED":
            raise AssertionError(f"Expected WAVE_PEEK_DISABLED, got {wb_err}")

        notes_res = await mcp.call_tool("inspect", {"target": "notes"})
        if notes_res.is_error:
            raise AssertionError(f"inspect(notes) failed: {notes_res.content}")
        summary["steps"]["inspect"] = {
            "holder_count": len((topo.get("topology") or {}).get("towers") or {}),
            "choke_holders": (topo.get("topology") or {}).get("choke_holders") or [],
            "wave_peek_guard": wb_err["code"],
            "notes_loaded": True,
        }

        # 5. act(): strict semantic allowlist + paused batch build + Fail-Fast check
        disallowed = await mcp.call_tool("act", {"orders": [{"cmd": "run_lua", "code": "return 1"}]})
        if not disallowed.is_error or _parse_json_content(disallowed)["error"].get("code") != "DISALLOWED_COMMAND":
            raise AssertionError(f"Expected DISALLOWED_COMMAND for run_lua, got: {disallowed.content}")

        build_target = None
        for t in obs.get("towers") or []:
            builds = t.get("affordable_builds") or []
            if t.get("state") == "holder" and builds:
                # Prefer barrack if affordable so we can also verify rally guard, else first affordable build
                chosen = next((b for b in builds if "barrack" in str(b.get("template"))), builds[0])
                build_target = (t["holder_id"], chosen["template"], chosen["price"])
                break
        if build_target is None:
            raise AssertionError("No empty holder with affordable build_options found on current stage")

        hid, tmpl, expected_price = build_target
        gold_before = obs["battle"]["gold"]
        batch_res = await mcp.call_tool(
            "act",
            {
                "orders": [
                    {"cmd": "set_paused", "paused": True},
                    {"cmd": "build_tower", "holder_id": hid, "template": tmpl},
                ]
            },
        )
        if batch_res.is_error:
            raise AssertionError(f"Paused batch build failed: {batch_res.content}")
        batch_data = _parse_json_content(batch_res)
        if batch_data["executed_count"] != 2 or batch_data["gold"] != gold_before - expected_price:
            raise AssertionError(f"Unexpected batch build result: {batch_data}")

        # Fail-Fast mid-batch verification (step 0 ok, step 1 invalid target, step 2 skipped)
        ff_res = await mcp.call_tool(
            "act",
            {
                "orders": [
                    {"cmd": "set_paused", "paused": True},
                    {"cmd": "sell_tower", "holder_id": "__nonexistent_holder__"},
                    {"cmd": "send_next_wave"},
                ]
            },
        )
        if not ff_res.is_error:
            raise AssertionError("Expected mid-batch Fail-Fast error!")
        ff_data = _parse_json_content(ff_res)
        if ff_data.get("executed_count") != 1 or ff_data.get("failed_step") != 1:
            raise AssertionError(f"Fail-Fast metadata mismatch: {ff_data}")
        summary["steps"]["act_build_and_fail_fast"] = {
            "disallowed_run_lua_guard": True,
            "built_holder_id": hid,
            "template": tmpl,
            "gold_before": gold_before,
            "gold_after": batch_data["gold"],
            "fail_fast_verified": True,
            "fail_fast_code": ff_data["error"]["code"],
        }

        # 6. execute(): unpause -> let construction finish -> auto-pause -> fresh digest + map
        exec_res = await mcp.call_tool(
            "execute",
            {
                "max_seconds": 1.2,
                "pause_on": ["wave_start", "new_enemy_type", "leak_danger", "hero_died"],
                "include_map": True,
            },
        )
        if exec_res.is_error:
            raise AssertionError(f"execute() failed: {exec_res.content}")
        if len(exec_res.content) != 2 or exec_res.content[1].type != "image":
            raise AssertionError("execute(include_map=True) did not return native ImageContent")
        exec_data = _parse_json_content(exec_res)
        if not exec_data.get("paused"):
            raise AssertionError(f"Expected battle to be paused after execute(), got: {exec_data.get('paused')}")
        summary["steps"]["execute"] = {
            "stop_reason": exec_data.get("stop_reason"),
            "elapsed_wall_seconds": exec_data.get("elapsed_wall_seconds"),
            "tick_after": exec_data["battle"]["tick"],
            "new_event_count": len(exec_data.get("new_events") or []),
            "returned_native_image": True,
        }

        # 7. Adaptive positive-branch checks for move_hero & cast_ability (full live on Stage 2+, guard on Stage 1 Wave 0)
        road_pts = _iter_valid_road_points(topo, exec_data.get("towers") or [])
        heroes = exec_data.get("heroes") or []
        living_hero = next((h for h in heroes if not h.get("dead")), None)
        if living_hero is not None and road_pts:
            moved_pt = None
            last_err = None
            for pt in road_pts[:8]:
                mh_res = await mcp.call_tool(
                    "act",
                    {"orders": [{"cmd": "move_hero", "hero_id": living_hero["id"], "x": pt[0], "y": pt[1]}]},
                )
                if not mh_res.is_error:
                    moved_pt = pt
                    break
                last_err = _parse_json_content(mh_res).get("error")
            if moved_pt is None:
                raise AssertionError(f"Live move_hero failed across {min(len(road_pts), 8)} road candidates: {last_err}")
            summary["steps"]["move_hero"] = {
                "mode": "live_moved",
                "hero_id": living_hero["id"],
                "target": {"x": moved_pt[0], "y": moved_pt[1]},
            }
        else:
            mh_guard = await mcp.call_tool("act", {"orders": [{"cmd": "move_hero", "x": 300.0, "y": 400.0}]})
            if not mh_guard.is_error:
                raise AssertionError("Expected HERO_ABSENT error when no hero is present")
            summary["steps"]["move_hero"] = {
                "mode": "guard_verified",
                "error_code": _parse_json_content(mh_guard)["error"]["code"],
                "note": "Enter Stage 2+ (or Stage 1 Wave 5) for live hero movement positive branch",
            }

        abilities = exec_data.get("abilities") or []
        usable_ab = next((a for a in abilities if a.get("usable")), None)
        if usable_ab is not None and road_pts:
            cast_pt = None
            last_err = None
            for pt in road_pts[:8]:
                ca_res = await mcp.call_tool(
                    "act",
                    {"orders": [{"cmd": "cast_ability", "ability_id": usable_ab["id"], "x": pt[0], "y": pt[1]}]},
                )
                if not ca_res.is_error:
                    cast_pt = pt
                    break
                last_err = _parse_json_content(ca_res).get("error")
            if cast_pt is None:
                raise AssertionError(f"Live cast_ability failed across {min(len(road_pts), 8)} road candidates: {last_err}")
            summary["steps"]["cast_ability"] = {
                "mode": "live_cast",
                "ability_id": usable_ab["id"],
                "target": {"x": cast_pt[0], "y": cast_pt[1]},
            }
        else:
            first_ab = abilities[0]["id"] if abilities else "power_1"
            ca_guard = await mcp.call_tool(
                "act",
                {"orders": [{"cmd": "cast_ability", "ability_id": first_ab, "x": 300.0, "y": 400.0}]},
            )
            if not ca_guard.is_error:
                raise AssertionError("Expected ability unavailable/locked error")
            summary["steps"]["cast_ability"] = {
                "mode": "guard_verified",
                "ability_id": first_ab,
                "error_code": _parse_json_content(ca_guard)["error"]["code"],
                "note": "Enter Stage 2+ (or Stage 1 Wave 2+) for live ability cast positive branch",
            }

        # 8. restart_level via act() -> persists blackbox & notes into data_dir, cleanly resets stage
        rst_res = await mcp.call_tool(
            "act",
            {
                "orders": [{"cmd": "restart_level"}],
                "adjustments": ["Phase 3 live MCP smoke test reset"],
            },
        )
        if rst_res.is_error:
            raise AssertionError(f"restart_level via act() failed: {rst_res.content}")
        rst_data = _parse_json_content(rst_res)
        prev_attr = rst_data["results"][0].get("previous_run_attribution")
        if not prev_attr or not Path(prev_attr["run_file"]).is_file() or not Path(prev_attr["note_file"]).is_file():
            raise AssertionError(f"Expected blackbox & notes persisted on restart, got: {prev_attr}")
        if rst_data["wave"] != 0 or rst_data["gold"] != gold_before:
            raise AssertionError(f"Unexpected post-restart state: wave={rst_data['wave']} gold={rst_data['gold']}")
        summary["steps"]["restart_and_persistence"] = {
            "wave_after": rst_data["wave"],
            "gold_after": rst_data["gold"],
            "run_file": prev_attr["run_file"],
            "note_file": prev_attr["note_file"],
        }
    finally:
        sess.close()

    hash_after = sha256_file(SLOT_1_PATH) if check_slot1_hash else None
    summary["slot_1_hash_after"] = hash_after
    summary["slot_1_untouched"] = (hash_before == hash_after) if check_slot1_hash else None
    if check_slot1_hash and hash_before != hash_after:
        raise AssertionError(f"CRITICAL: slot_1.lua hash changed! before={hash_before} after={hash_after}")

    summary["status"] = "PASS"
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 3 live end-to-end MCP smoke test (Slot 3 only).")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Directory for runs/, notes/, and latest_overlay.png (default: a new temporary directory)",
    )
    parser.add_argument("--skip-slot1-hash", action="store_true")
    args = parser.parse_args()

    result = asyncio.run(
        run_smoke_async(
            host=args.host,
            port=args.port,
            data_dir=Path(args.data_dir or tempfile.mkdtemp(prefix="kr_smoke_")),
            check_slot1_hash=not args.skip_slot1_hash,
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
