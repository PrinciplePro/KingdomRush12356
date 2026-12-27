"""Phase 1B live smoke verification against KR3 on disposable Slot 3.

Verifies native "front-door" write actions, paused-state immediate settlement,
terrain/range validation, deferred restart with TCP socket keepalive, and
zero modification to user's Slot 1 save (`slot_1.lua`).

Usage:
    .venv\\Scripts\\python.exe scripts\\smoke_phase1b.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tactics.bridge_client import (
    BridgeCommandError,
    BridgeError,
    DEFAULT_HOST,
    DEFAULT_PORT,
    KRBridgeClient,
)

SLOT_1_PATH = Path(os.environ.get("APPDATA", "")) / "kingdom_rush_origins" / "slot_1.lua"


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest().upper()


def iter_rally_candidates(tower: dict[str, Any], paths: list[dict[str, Any]]) -> list[tuple[float, float]]:
    """Return candidate road points inside barrack rally_range (preferring points distinct from current rally_pos)."""
    cur = tower.get("rally_pos") or tower.get("pos") or {"x": 0.0, "y": 0.0}
    cx, cy = float(cur["x"]), float(cur["y"])
    pos = tower.get("pos") or cur
    tx, ty = float(pos["x"]), float(pos["y"])
    rr = float(tower.get("rally_range") or 120.0)

    candidates: list[tuple[float, float, float]] = []
    for p in paths:
        if not p.get("active", True):
            continue
        for wp in p.get("waypoints", []):
            wx, wy = float(wp["x"]), float(wp["y"])
            edist = math.hypot(wx - tx, (wy - ty) / 0.7)
            delta = math.hypot(wx - cx, wy - cy)
            if edist <= rr * 0.9 and delta >= 6.0:
                candidates.append((delta, wx, wy))
    candidates.sort(reverse=True)
    out: list[tuple[float, float]] = [(wx, wy) for _, wx, wy in candidates]
    for dx, dy in ((12.0, 0.0), (-12.0, 0.0), (0.0, 12.0), (0.0, -12.0), (8.0, 8.0), (-8.0, -8.0), (0.0, 0.0)):
        out.append((round(cx + dx, 2), round(cy + dy, 2)))
    return out


def pick_road_waypoint(paths: list[dict[str, Any]], avoid_pos: dict[str, Any] | None = None) -> tuple[float, float]:
    candidates: list[tuple[float, float]] = []
    for p in paths:
        if not p.get("active", True):
            continue
        wps = p.get("waypoints", [])
        # Prefer interior waypoints (skip spawn/exit edge margins)
        mid = wps[1:-1] if len(wps) > 2 else wps
        for wp in mid:
            candidates.append((float(wp["x"]), float(wp["y"])))
    if not candidates:
        raise AssertionError("No active path waypoints reported by get_state()")
    if avoid_pos:
        ax, ay = float(avoid_pos["x"]), float(avoid_pos["y"])
        candidates.sort(key=lambda pt: math.hypot(pt[0] - ax, pt[1] - ay), reverse=True)
    return candidates[0]


def wait_construction_done(client: KRBridgeClient, holder_id: Any, timeout: float = 3.0) -> dict[str, Any]:
    client.set_paused(False)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            st = client.get_state()
            for t in st.get("towers", []):
                if str(t.get("holder_id")) == str(holder_id) and not t.get("constructing"):
                    return t
            time.sleep(0.1)
    finally:
        client.set_paused(True)
    raise AssertionError(f"Tower on holder_id={holder_id} did not finish construction within {timeout}s")


def run_smoke(host: str, port: int, check_slot1_hash: bool = True) -> dict[str, Any]:
    hash_before = sha256_file(SLOT_1_PATH) if check_slot1_hash else None
    summary: dict[str, Any] = {
        "host": host,
        "port": port,
        "slot_1_hash_before": hash_before,
        "steps": {},
    }

    with KRBridgeClient(host=host, port=port, timeout=5.0) as client:
        # 1. Ping & Slot 1 hard safety check
        pong = client.ping()
        if pong.get("game") != "kr3":
            raise AssertionError(f"Expected game='kr3', got {pong.get('game')!r}")
        if not str(pong.get("bridge_version", "")).startswith(("0.2.", "0.3.")):
            raise AssertionError(
                f"Game is running bridge_version={pong.get('bridge_version')!r}; "
                "relaunch Kingdom Rush Origins from Steam to load Phase 1B+ adapter!"
            )
        if pong.get("active_slot_idx") == 1:
            raise AssertionError("ABORT: active_slot_idx == 1 (user main save). Switch to Slot 3!")
        summary["ping"] = pong

        client.configure_auto_pause(enabled=False, clear_last=True)
        client.set_paused(True)
        st0 = client.get_state()
        if not st0.get("in_battle"):
            raise AssertionError(f"Expected active battle, got screen={st0.get('screen')!r}")
        if st0.get("pause_menu_open"):
            raise AssertionError("Close ESC pause menu before running smoke_phase1b.py")

        battle0 = st0["battle"]
        level_idx = battle0["level_idx"]
        gold0 = battle0["gold"]
        wave0 = battle0["wave_group_number"]
        summary["initial"] = {
            "level_idx": level_idx,
            "wave": wave0,
            "gold": gold0,
            "heroes": len(st0["heroes"]),
        }

        # Find an empty holder that offers a barrack build option
        holder = None
        barrack_opt = None
        alt_opt = None
        for t in st0["towers"]:
            if t.get("is_holder") and not t.get("blocked"):
                b_opts = t.get("build_options", [])
                for opt in b_opts:
                    if "barrack" in opt.get("template", ""):
                        holder = t
                        barrack_opt = opt
                    elif alt_opt is None and opt.get("affordable"):
                        alt_opt = opt
                if holder and barrack_opt:
                    break
        if not holder or not barrack_opt:
            raise AssertionError("No empty tower holder with barrack build option found")
        holder_id = holder["holder_id"]

        # 2. Build barrack while PAUSED (verifies immediate 2-tick settlement)
        b_res = client.build_tower(barrack_opt["template"], holder_id=holder_id)
        if not b_res.get("settled") or b_res.get("gold") != gold0 - barrack_opt["price"]:
            raise AssertionError(f"Unexpected build_tower settlement: {b_res!r}")
        if not (b_res.get("tower") and b_res["tower"].get("constructing")):
            raise AssertionError(f"Expected constructing=True right after build_tower: {b_res!r}")

        # Negative check: cannot sell or rally while constructing
        try:
            client.sell_tower(holder_id=holder_id)
            raise AssertionError("Expected TOWER_UNDER_CONSTRUCTION when selling during build_animation")
        except BridgeCommandError as exc:
            if exc.code != "TOWER_UNDER_CONSTRUCTION":
                raise AssertionError(f"Expected TOWER_UNDER_CONSTRUCTION, got {exc.code}") from exc

        summary["steps"]["build_barrack"] = {
            "holder_id": holder_id,
            "cost": b_res["cost"],
            "gold_after": b_res["gold"],
            "pulse_ticks": b_res["pulse_ticks"],
            "under_construction_guard": True,
        }

        # Wait ~0.8s sim time for build_animation to complete, then re-pause
        barrack_live = wait_construction_done(client, holder_id)
        if barrack_live.get("is_holder") or not barrack_live.get("can_rally"):
            raise AssertionError(f"Expected completed barrack with can_rally=True, got {barrack_live!r}")

        # 3. set_rally_point (negative OUT_OF_RANGE + positive road point)
        pos = barrack_live["pos"]
        try:
            client.set_rally_point(pos["x"] + 600.0, pos["y"] + 600.0, holder_id=holder_id)
            raise AssertionError("Expected OUT_OF_RANGE for far rally point")
        except BridgeCommandError as exc:
            if exc.code != "OUT_OF_RANGE":
                raise AssertionError(f"Expected OUT_OF_RANGE, got {exc.code}") from exc

        rally_res = None
        last_rally_err: Exception | None = None
        for rx, ry in iter_rally_candidates(barrack_live, st0["paths"]):
            try:
                rally_res = client.set_rally_point(rx, ry, holder_id=holder_id)
                break
            except BridgeCommandError as exc:
                if exc.code in ("OUT_OF_RANGE", "INVALID_TERRAIN"):
                    last_rally_err = exc
                    continue
                raise
        if rally_res is None:
            raise AssertionError(f"No valid rally candidate accepted: {last_rally_err}")
        summary["steps"]["set_rally_point"] = {
            "out_of_range_guard": True,
            "rally_pos": rally_res["rally_pos"],
        }

        # 4. upgrade_tower (live L1->L2 if unlocked on stage, or verify TOWER_LOCKED on Stage 1)
        st_bar = client.get_state()
        bar_now = next(t for t in st_bar["towers"] if str(t.get("holder_id")) == str(holder_id))
        up_opts = bar_now.get("upgrade_options", [])
        if up_opts and up_opts[0].get("affordable"):
            up_res = client.upgrade_tower(holder_id=holder_id, template=up_opts[0]["template"])
            if not up_res.get("settled") or up_res["tower"]["level"] < 2:
                raise AssertionError(f"upgrade_tower failed to settle to L2: {up_res!r}")
            summary["steps"]["upgrade_tower"] = {
                "mode": "live_upgraded",
                "template": up_res["template"],
                "cost": up_res["cost"],
                "gold_after": up_res["gold"],
                "new_level": up_res["tower"]["level"],
            }
        else:
            try:
                client.upgrade_tower(holder_id=holder_id)
                raise AssertionError("Expected TOWER_LOCKED / NO_UPGRADE_AVAILABLE when L2 is locked")
            except BridgeCommandError as exc:
                if exc.code not in ("TOWER_LOCKED", "UPGRADE_LOCKED", "NO_UPGRADE_AVAILABLE"):
                    raise AssertionError(f"Unexpected error on locked upgrade: {exc.code}") from exc
                summary["steps"]["upgrade_tower"] = {
                    "mode": "stage_locked_guard_verified",
                    "error_code": exc.code,
                }

        # 5. sell_tower + immediate same-pause rebuild with refund (zero race check!)
        gold_pre_sell = client.get_state()["battle"]["gold"]
        sell_res = client.sell_tower(holder_id=holder_id)
        if not sell_res.get("settled") or sell_res.get("refund", 0) <= 0:
            raise AssertionError(f"sell_tower did not refund immediately: {sell_res!r}")
        if not (sell_res.get("tower") and sell_res["tower"].get("is_holder")):
            raise AssertionError(f"sell_tower did not restore tower_holder: {sell_res!r}")
        if wave0 == 0 and sell_res["gold"] != gold0:
            raise AssertionError(f"Expected 100% Wave-0 refund back to {gold0}, got {sell_res['gold']}")

        rebuild_tpl = (alt_opt or barrack_opt)["template"]
        reb_res = client.build_tower(rebuild_tpl, holder_id=holder_id)
        if not reb_res.get("settled") or reb_res["gold"] >= sell_res["gold"]:
            raise AssertionError(f"Same-pause rebuild after sell failed: {reb_res!r}")
        summary["steps"]["sell_and_same_pause_rebuild"] = {
            "gold_pre_sell": gold_pre_sell,
            "refund": sell_res["refund"],
            "gold_after_sell": sell_res["gold"],
            "rebuild_template": reb_res["template"],
            "gold_after_rebuild": reb_res["gold"],
        }

        # 6. send_next_wave
        st_pre_wave = client.get_state()
        if st_pre_wave["battle"].get("next_wave_group_ready"):
            w_res = client.send_next_wave()
            if w_res["wave_group_number"] <= wave0:
                raise AssertionError(f"send_next_wave did not increment wave: {w_res!r}")
            summary["steps"]["send_next_wave"] = {
                "wave_after": w_res["wave_group_number"],
                "settled": w_res["settled"],
            }
        else:
            summary["steps"]["send_next_wave"] = {"mode": "skipped_not_ready"}

        # 7. move_hero (live if hero on field, else verify HERO_ABSENT guard)
        st_mid = client.get_state()
        if st_mid["heroes"]:
            h0 = st_mid["heroes"][0]
            try:
                client.move_hero(-500.0, -500.0, hero_id=h0["id"])
                raise AssertionError("Expected INVALID_TERRAIN/UNREACHABLE_TARGET for off-map hero move")
            except BridgeCommandError as exc:
                if exc.code not in ("INVALID_TERRAIN", "UNREACHABLE_TARGET"):
                    raise AssertionError(f"Unexpected hero invalid-target error: {exc.code}") from exc
            hx, hy = pick_road_waypoint(st_mid["paths"], avoid_pos=h0.get("pos"))
            mh_res = client.move_hero(hx, hy, hero_id=h0["id"])
            summary["steps"]["move_hero"] = {
                "mode": "live_moved",
                "hero_id": mh_res["hero_id"],
                "rally_pos": mh_res["rally_pos"],
            }
        else:
            try:
                client.move_hero(500.0, 300.0)
                raise AssertionError("Expected HERO_ABSENT when hero_count == 0")
            except BridgeCommandError as exc:
                if exc.code != "HERO_ABSENT":
                    raise AssertionError(f"Expected HERO_ABSENT, got {exc.code}") from exc
                summary["steps"]["move_hero"] = {
                    "mode": "hero_absent_guard_verified",
                    "note": "Stage 1 spawns Eridan at Wave 5 (manual_hero_insertion); run on Stage 2+ for live hero move",
                }

        # 8. cast_ability (live if any ability usable, else verify locked/hero_absent guard)
        usable_ab = next((a for a in st_mid["abilities"] if a.get("usable")), None)
        if usable_ab is not None:
            ax, ay = pick_road_waypoint(st_mid["paths"])
            if usable_ab.get("target_mode") == "point":
                try:
                    client.cast_ability(usable_ab["id"], x=-500.0, y=-500.0)
                    raise AssertionError("Expected INVALID_TERRAIN for off-map cast_ability")
                except BridgeCommandError as exc:
                    if exc.code != "INVALID_TERRAIN":
                        raise AssertionError(f"Expected INVALID_TERRAIN, got {exc.code}") from exc
            cast_res = client.cast_ability(usable_ab["id"], x=ax, y=ay)
            ab_after = cast_res["ability"]
            if ab_after.get("usable") is not False:
                raise AssertionError(f"Ability should enter cooldown after cast: {cast_res!r}")
            summary["steps"]["cast_ability"] = {
                "mode": "live_cast",
                "ability_id": usable_ab["id"],
                "target": cast_res["target"],
                "mode_after": ab_after["mode"],
            }
        else:
            locked_ab = st_mid["abilities"][0]
            try:
                client.cast_ability(locked_ab["id"], x=500.0, y=300.0)
                raise AssertionError("Expected locked/hero guard on unavailable ability")
            except BridgeCommandError as exc:
                summary["steps"]["cast_ability"] = {
                    "mode": "locked_guard_verified",
                    "ability_id": locked_ab["id"],
                    "error_code": exc.code,
                    "note": "Stage 1 unlocks abilities at Waves 2/3/6; run on Stage 2+ for live cast",
                }

        # 9. restart_level (reply-before-reload + TCP keepalive + full state/tracker reset!)
        r_res = client.restart_level()
        if not (r_res.get("restarting") and r_res.get("deferred")):
            raise AssertionError(f"Unexpected restart_level reply: {r_res!r}")

        # Verify SAME open TCP connection survives restart and observes clean Wave 0 + gold0!
        deadline = time.monotonic() + 8.0
        restarted_state = None
        while time.monotonic() < deadline:
            time.sleep(0.2)
            st_post = client.get_state()
            if (
                st_post.get("in_battle")
                and st_post["battle"]["wave_group_number"] == 0
                and st_post["battle"]["gold"] == gold0
                and st_post.get("last_auto_pause") is None
            ):
                restarted_state = st_post
                break
        if restarted_state is None:
            raise AssertionError("Level did not reset to Wave 0 + initial gold on same TCP connection after restart_level")

        summary["steps"]["restart_level"] = {
            "deferred_reply": True,
            "same_socket_alive": True,
            "wave_after": restarted_state["battle"]["wave_group_number"],
            "gold_after": restarted_state["battle"]["gold"],
            "last_auto_pause": restarted_state.get("last_auto_pause"),
        }

    # 10. Hard redline check: slot_1.lua SHA256 unchanged!
    if check_slot1_hash:
        hash_after = sha256_file(SLOT_1_PATH)
        summary["slot_1_hash_after"] = hash_after
        if hash_before != hash_after:
            raise AssertionError(f"CRITICAL: slot_1.lua hash changed! {hash_before} -> {hash_after}")
        summary["slot_1_untouched"] = True

    summary["status"] = "PASS"
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 1B live smoke verification for KR3 write bridge.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--skip-slot1-hash", action="store_true")
    args = parser.parse_args()

    try:
        result = run_smoke(host=args.host, port=args.port, check_slot1_hash=not args.skip_slot1_hash)
    except (BridgeError, AssertionError, ValueError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
