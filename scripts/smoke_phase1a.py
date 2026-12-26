"""Phase 1A live smoke verification against KR3 (Slot 3, Stage 1).

Usage:
    .venv\\Scripts\\python.exe scripts\\smoke_phase1a.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tactics.bridge_client import BridgeError, DEFAULT_HOST, DEFAULT_PORT, KRBridgeClient


def run_smoke(host: str, port: int, pause_wait: float, resume_wait: float, auto_pause_sec: float) -> dict:
    summary: dict = {
        "host": host,
        "port": port,
        "verified_paused": False,
        "verified_resumed": False,
        "verified_auto_pause": False,
    }

    with KRBridgeClient(host=host, port=port, timeout=5.0) as client:
        # 1. Ping & Slot 1 hard safety check
        pong = client.ping()
        if pong.get("game") != "kr3":
            raise AssertionError(f"Expected game='kr3', got {pong.get('game')!r}")
        slot_idx = pong.get("active_slot_idx")
        if slot_idx == 1:
            raise AssertionError("ABORT: active_slot_idx == 1 (user main save). Switch to Slot 3!")
        summary["ping"] = pong

        # 2. Read-only state snapshot (allow_wave_peek=False default)
        state = client.get_state(allow_wave_peek=False)
        if not state.get("in_battle"):
            raise AssertionError(
                f"Expected active battle (in_battle=True), got screen={state.get('screen')!r}, "
                f"in_battle={state.get('in_battle')!r}"
            )
        if state.get("pause_menu_open"):
            raise AssertionError("Native ESC pause menu is open; close it before running smoke test")
        if "waves_peek" in state and state["waves_peek"] is not None:
            raise AssertionError("waves_peek must be omitted/None when allow_wave_peek=False")

        for key in ("heroes", "abilities", "towers", "enemies", "paths"):
            if not isinstance(state.get(key), list):
                raise AssertionError(f"Expected '{key}' to be a list, got {type(state.get(key)).__name__}")

        battle = state["battle"]
        towers = state["towers"]
        holders_with_options = [t for t in towers if t.get("build_options") or t.get("upgrade_options")]
        summary["snapshot"] = {
            "screen": state["screen"],
            "active_slot_idx": state["active_slot_idx"],
            "level_idx": battle["level_idx"],
            "wave": f"{battle['wave_group_number']}/{battle['wave_group_total']}",
            "lives": battle["lives"],
            "gold": battle["gold"],
            "tick": battle["tick"],
            "tick_ts": battle["tick_ts"],
            "tower_count": len(towers),
            "towers_with_dynamic_options": len(holders_with_options),
            "hero_count": len(state["heroes"]),
            "ability_count": len(state["abilities"]),
            "enemy_count": len(state["enemies"]),
            "path_count": len(state["paths"]),
        }

        # 3. Opt-in wave peek switch check
        state_peek = client.get_state(allow_wave_peek=True)
        waves_peek = state_peek.get("waves_peek")
        if not isinstance(waves_peek, dict) or not isinstance(waves_peek.get("groups"), list):
            raise AssertionError("Expected waves_peek dict with groups list when allow_wave_peek=True")
        summary["waves_peek_groups"] = len(waves_peek["groups"])

        # 4. Bidirectional pause check: pause freezes tick, resume advances tick
        client.configure_auto_pause(enabled=False, clear_last=True)

        p_res = client.set_paused(True)
        if p_res.get("paused") is not True:
            raise AssertionError(f"Expected paused=True, got {p_res!r}")
        tick_paused_0 = client.get_state()["battle"]["tick"]
        time.sleep(pause_wait)
        s_paused_1 = client.get_state()
        tick_paused_1 = s_paused_1["battle"]["tick"]
        if tick_paused_1 != tick_paused_0 or s_paused_1.get("paused") is not True:
            raise AssertionError(
                f"Pause failed to freeze tick: tick {tick_paused_0} -> {tick_paused_1}, "
                f"paused={s_paused_1.get('paused')}"
            )
        summary["verified_paused"] = True
        summary["tick_paused"] = [tick_paused_0, tick_paused_1]

        r_res = client.set_paused(False)
        if r_res.get("paused") is not False:
            raise AssertionError(f"Expected paused=False, got {r_res!r}")
        time.sleep(resume_wait)
        s_resumed = client.get_state()
        tick_resumed = s_resumed["battle"]["tick"]
        if tick_resumed <= tick_paused_1 or s_resumed.get("paused") is not False:
            raise AssertionError(
                f"Resume failed to advance tick: paused_tick={tick_paused_1}, resumed_tick={tick_resumed}, "
                f"paused={s_resumed.get('paused')}"
            )
        summary["verified_resumed"] = True
        summary["tick_resumed"] = tick_resumed

        # 5. Minimal simulation-clock auto-pause verification (max_run_seconds)
        client.configure_auto_pause(
            enabled=True,
            wave_start=True,
            new_enemy_type=True,
            leak_danger=True,
            max_run_seconds=auto_pause_sec,
            clear_last=True,
        )
        deadline = time.monotonic() + max(3.0, auto_pause_sec * 4.0)
        auto_state = None
        while time.monotonic() < deadline:
            cur = client.get_state()
            if cur.get("paused") is True and cur.get("last_auto_pause") is not None:
                auto_state = cur
                break
            time.sleep(0.1)

        if auto_state is None:
            raise AssertionError(
                f"Auto-pause did not trigger within timeout for max_run_seconds={auto_pause_sec}"
            )
        summary["verified_auto_pause"] = True
        summary["last_auto_pause"] = auto_state["last_auto_pause"]

        # Disable timer auto-pause afterward and leave battle safely paused
        client.configure_auto_pause(enabled=False)

    summary["status"] = "PASS"
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1A live smoke verification for KR3 bridge.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--pause-wait", type=float, default=0.35)
    parser.add_argument("--resume-wait", type=float, default=0.45)
    parser.add_argument("--auto-pause-sec", type=float, default=0.5)
    args = parser.parse_args()

    try:
        result = run_smoke(
            host=args.host,
            port=args.port,
            pause_wait=args.pause_wait,
            resume_wait=args.resume_wait,
            auto_pause_sec=args.auto_pause_sec,
        )
    except (BridgeError, AssertionError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
