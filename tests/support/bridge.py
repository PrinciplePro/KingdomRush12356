"""Loopback stand-ins for the game bridge."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable
from typing import Any


def make_initial_state() -> dict[str, Any]:
    return {
        "game": "kr3",
        "screen": "game",
        "in_battle": True,
        "active_slot_idx": 3,
        "slot_1_protected": False,
        "paused": True,
        "pause_menu_open": False,
        "notification_open": False,
        "event_seq": 0,
        "last_auto_pause": None,
        "auto_pause_config": {
            "enabled": True,
            "wave_start": True,
            "new_enemy_type": True,
            "leak_danger": True,
            "leak_danger_nodes": 12,
            "max_run_seconds": 0,
            "gold_threshold": 0,
            "hero_low_hp": 0,
            "hero_died": True,
        },
        "battle": {
            "level_idx": 1,
            "level_mode": 1,
            "level_difficulty": 2,
            "wave_group_number": 0,
            "wave_group_total": 6,
            "waves_finished": False,
            "next_wave_group_ready": True,
            "lives": 20,
            "gold": 320,
            "score": 0,
            "tick": 120,
            "tick_ts": 2.0,
            "tick_length": 1 / 60,
            "game_outcome": None,
        },
        "towers": [
            {
                "id": 101,
                "holder_id": "29",
                "template_name": "tower_holder_elven_woods",
                "type": "holder",
                "level": 0,
                "is_holder": True,
                "constructing": False,
                "can_rally": False,
                "pos": {"x": 240.0, "y": 360.0},
                "range_offset": {"x": 0.0, "y": 0.0},
                "build_options": [
                    {
                        "template": "tower_build_barrack",
                        "target_template": "tower_barrack_1",
                        "price": 100,
                        "affordable": True,
                    },
                    {
                        "template": "tower_build_archer",
                        "target_template": "tower_archer_1",
                        "price": 70,
                        "affordable": True,
                    },
                ],
                "upgrade_options": [],
                "power_options": [],
            },
            {
                "id": 102,
                "holder_id": "30",
                "template_name": "tower_archer_1",
                "type": "archer",
                "level": 1,
                "is_holder": False,
                "constructing": False,
                "can_rally": False,
                "attack_range": 170.0,
                "pos": {"x": 520.0, "y": 350.0},
                "range_offset": {"x": 0.0, "y": 0.0},
                "build_options": [],
                "upgrade_options": [
                    {"template": "tower_archer_2", "price": 110, "affordable": True},
                ],
                "power_options": [],
            },
        ],
        "heroes": [
            {
                "id": 501,
                "template_name": "hero_elves_archer",
                "hp": 320.0,
                "hp_max": 320.0,
                "dead": False,
                "level": 1,
                "pos": {"x": 300.0, "y": 400.0},
                "rally_pos": {"x": 300.0, "y": 400.0},
            }
        ],
        "abilities": [
            {
                "id": "power_1",
                "kind": "thunderbolt",
                "slot": 1,
                "target_mode": "point",
                "usable": True,
                "unusable_reason": None,
                "cooldown_remaining": 0.0,
            },
            {
                "id": "power_2",
                "kind": "reinforcements",
                "slot": 2,
                "target_mode": "point",
                "usable": True,
                "unusable_reason": None,
                "cooldown_remaining": 0.0,
            },
        ],
        "enemies": [
            {
                "id": 9001,
                "template_name": "enemy_gnoll_reaver",
                "hp": 110.0,
                "hp_max": 120.0,
                "armor": 0.5,
                "magic_armor": 0.0,
                "flying": False,
                "lives_cost": 1,
                "path_index": 1,
                "nodes_to_goal": 22,
                "speed": 45.0,
                "pos": {"x": 200.0, "y": 400.0},
            }
        ],
        "paths": [
            {
                "path_index": 1,
                "active": True,
                "waypoints": [
                    {"x": 80.0, "y": 400.0},
                    {"x": 240.0, "y": 400.0},
                    {"x": 520.0, "y": 400.0},
                    {"x": 880.0, "y": 400.0},
                ],
            },
            {
                "path_index": 2,
                "active": True,
                "waypoints": [
                    {"x": 80.0, "y": 240.0},
                    {"x": 240.0, "y": 380.0},
                    {"x": 520.0, "y": 400.0},
                    {"x": 880.0, "y": 400.0},
                ],
            },
        ],
    }


class _LoopbackServer:
    """Ephemeral port, one thread per connection. Subclasses answer requests in `_handle_req`."""

    def __init__(self) -> None:
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(4)
        self._srv.settimeout(0.05)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._srv.close()
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(0.05)
            buf = bytearray()
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(8192)
                except TimeoutError:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                buf.extend(chunk)
                while b"\n" in buf:
                    end = buf.index(b"\n")
                    line = bytes(buf[:end])
                    del buf[: end + 1]
                    if line.strip():
                        conn.sendall((json.dumps(self._handle_req(json.loads(line))) + "\n").encode("utf-8"))

    def _handle_req(self, req: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError


class RawServer(_LoopbackServer):
    """Hands the bare socket to a callback, for framing and malformed replies."""

    def __init__(self, handler_fn: Callable[[socket.socket], None]) -> None:
        super().__init__()
        self._handler_fn = handler_fn

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(1.0)
            self._handler_fn(conn)


class CallbackBridgeServer(_LoopbackServer):
    """Delegates each request to a callback."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        super().__init__()
        self._handler = handler

    def __enter__(self) -> CallbackBridgeServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _handle_req(self, req: dict[str, Any]) -> dict[str, Any]:
        resp = self._handler(str(req.get("cmd")), dict(req.get("params") or {}))
        resp["id"] = req.get("id")
        return resp


class MockBridgeServer(_LoopbackServer):
    """Small stateful KR3 battle: builds, rallies, advances, loses and restarts."""

    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, Any] = make_initial_state()
        self.events: list[dict[str, Any]] = []
        self.next_seq: int = 1
        self.received_cmds: list[tuple[str, dict[str, Any]]] = []
        self.unpause_behavior: str = "auto_pause"  # auto_pause | defeat | never_pause | esc_menu | notification
        self.dismiss_polls_remaining: int = 0
        self._lock = threading.Lock()
        self.start()

    def close(self) -> None:
        self.stop()

    def _push_event(self, ev_type: str, data: dict[str, Any]) -> None:
        seq = self.next_seq
        self.next_seq += 1
        self.events.append(
            {
                "seq": seq,
                "type": ev_type,
                "tick": self.state["battle"]["tick"],
                "tick_ts": self.state["battle"]["tick_ts"],
                "wave": self.state["battle"]["wave_group_number"],
                "data": data,
            }
        )
        self.state["event_seq"] = seq

    def _handle_req(self, req: dict[str, Any]) -> dict[str, Any]:
        req_id = req.get("id")
        cmd = req.get("cmd")
        params = req.get("params") or {}
        with self._lock:
            self.received_cmds.append((str(cmd), dict(params)))

            if cmd == "ping":
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "game": "kr3",
                        "version": "kr3-desktop-6.4.46",
                        "bridge_version": "0.3.0-phase2",
                        "host": "127.0.0.1",
                        "port": self.port,
                        "screen": self.state["screen"],
                        "active_slot_idx": 3,
                        "slot_1_protected": False,
                    },
                }

            if cmd == "get_state":
                if self.dismiss_polls_remaining > 0:
                    self.dismiss_polls_remaining -= 1
                    if self.dismiss_polls_remaining == 0:
                        self.state["notification_open"] = False
                snap = json.loads(json.dumps(self.state))
                if params.get("allow_wave_peek"):
                    snap["waves_peek"] = [{"wave": 1, "enemies": ["enemy_gnoll_reaver"]}]
                return {"id": req_id, "ok": True, "data": snap}

            if cmd == "get_events":
                since = int(params.get("since_seq") or 0)
                limit = int(params.get("limit") or 100)
                evs = [e for e in self.events if e["seq"] > since][:limit]
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "events": evs,
                        "last_seq": self.next_seq - 1,
                        "dropped": 0,
                    },
                }

            if cmd == "configure_auto_pause":
                cfg = self.state["auto_pause_config"]
                for k, v in params.items():
                    if k == "clear_last" and v:
                        self.state["last_auto_pause"] = None
                    else:
                        cfg[k] = v
                return {"id": req_id, "ok": True, "data": {"auto_pause_config": dict(cfg)}}

            if cmd == "set_paused":
                paused = bool(params.get("paused"))
                self.state["paused"] = paused
                if not paused:
                    mode = self.unpause_behavior
                    if mode == "auto_pause":
                        self.state["battle"]["tick"] += 60
                        self.state["battle"]["tick_ts"] += 1.0
                        self.state["battle"]["wave_group_number"] = 1
                        self._push_event("wave_start", {"wave": 1, "gold": self.state["battle"]["gold"]})
                        self.state["paused"] = True
                        self.state["last_auto_pause"] = {
                            "reason": "wave_start",
                            "detail": {"wave": 1},
                            "tick": self.state["battle"]["tick"],
                            "tick_ts": self.state["battle"]["tick_ts"],
                            "wave": 1,
                        }
                    elif mode == "defeat":
                        self.state["battle"]["tick"] += 120
                        self.state["battle"]["tick_ts"] += 2.0
                        self.state["battle"]["wave_group_number"] = 2
                        self.state["battle"]["gold"] = 180
                        self.state["battle"]["lives"] = 0
                        self._push_event(
                            "enemy_leaked",
                            {
                                "template_name": "enemy_gnoll_burner",
                                "lives_cost": 20,
                                "path_index": 1,
                                "armor": 0.6,
                                "magic_armor": 0.0,
                                "flying": False,
                                "idle_gold": 180,
                                "ready_abilities": ["power_1"],
                            },
                        )
                        outcome = {"victory": False, "stars": 0, "lives_left": 0}
                        self.state["battle"]["game_outcome"] = outcome
                        self.state["in_battle"] = False
                        self._push_event("game_outcome", {"outcome": outcome})
                    elif mode == "esc_menu":
                        self.state["pause_menu_open"] = True
                    elif mode == "notification":
                        self.state["notification_open"] = True
                    elif mode == "never_pause":
                        self.state["paused"] = False
                return {"id": req_id, "ok": True, "data": {"paused": self.state["paused"]}}

            if cmd == "build_tower":
                hid = str(params.get("holder_id"))
                tmpl = params.get("template")
                for t in self.state["towers"]:
                    if str(t.get("holder_id")) == hid:
                        if not t.get("is_holder"):
                            return {
                                "id": req_id,
                                "ok": False,
                                "error": {"code": "INVALID_TARGET", "message": "Already built"},
                            }
                        cost = 100 if tmpl == "tower_build_barrack" else 70
                        if self.state["battle"]["gold"] < cost:
                            return {
                                "id": req_id,
                                "ok": False,
                                "error": {"code": "INSUFFICIENT_GOLD", "message": "Not enough gold"},
                            }
                        self.state["battle"]["gold"] -= cost
                        t["is_holder"] = False
                        t["type"] = "barrack" if "barrack" in str(tmpl) else "archer"
                        t["level"] = 1
                        t["template_name"] = "tower_barrack_1" if "barrack" in str(tmpl) else "tower_archer_1"
                        t["can_rally"] = t["type"] == "barrack"
                        t["rally_pos"] = {"x": 240.0, "y": 400.0}
                        t["rally_range"] = 120.0
                        t["build_options"] = []
                        return {
                            "id": req_id,
                            "ok": True,
                            "data": {"action": "build_tower", "cost": cost, "gold": self.state["battle"]["gold"]},
                        }
                return {"id": req_id, "ok": False, "error": {"code": "INVALID_TARGET", "message": "Holder not found"}}

            if cmd == "set_rally_point":
                x = float(params.get("x", 0.0))
                y = float(params.get("y", 0.0))
                if abs(x - 240.0) > 200.0 or abs(y - 360.0) > 200.0:
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "OUT_OF_RANGE", "message": "Rally point outside range"},
                    }
                for t in self.state["towers"]:
                    if str(t.get("holder_id")) == str(params.get("holder_id")):
                        t["rally_pos"] = {"x": x, "y": y}
                        return {"id": req_id, "ok": True, "data": {"action": "set_rally_point", "rally_pos": {"x": x, "y": y}}}
                return {"id": req_id, "ok": False, "error": {"code": "INVALID_TARGET", "message": "Tower not found"}}

            if cmd == "dismiss_notification":
                if not self.state["notification_open"]:
                    return {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "NO_NOTIFICATION_OPEN", "message": "No notification open"},
                    }
                self.dismiss_polls_remaining = 2
                self.state["paused"] = bool(params.get("keep_paused", True))
                return {
                    "id": req_id,
                    "ok": True,
                    "data": {
                        "action": "dismiss_notification",
                        "dismissing": True,
                        "notification_open": True,
                        "paused": self.state["paused"],
                    },
                }

            if cmd == "restart_level":
                self.state = make_initial_state()
                self.state["battle"]["tick"] = 5
                self.state["battle"]["tick_ts"] = 0.08
                self.events.clear()
                self.next_seq = 1
                return {"id": req_id, "ok": True, "data": {"action": "restart_level", "restarting": True, "deferred": True}}

            return {
                "id": req_id,
                "ok": False,
                "error": {"code": "UNKNOWN_COMMAND", "message": f"Unknown cmd: {cmd}"},
            }
