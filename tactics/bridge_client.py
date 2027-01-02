"""Minimal fail-fast loopback TCP NDJSON client for KR adapters."""

from __future__ import annotations

import json
import logging
import select
import socket
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18770
DEFAULT_TIMEOUT = 5.0
MAX_LINE_BYTES = 1024 * 1024
# Numeric auto-pause settings. Every other one is a switch.
PAUSE_THRESHOLDS = frozenset({
    "leak_danger_nodes", "leak_critical_nodes", "leak_danger_eta", "leak_critical_eta",
    "max_run_seconds", "gold_threshold", "hero_low_hp",
})


class BridgeError(RuntimeError):
    """Base error for KR NDJSON bridge communication."""


class BridgeConnectionError(BridgeError):
    """Raised when connecting or communicating over TCP fails."""


class BridgeProtocolError(BridgeError):
    """Raised when the bridge sends malformed or mismatched NDJSON."""


class BridgeCommandError(BridgeError):
    """Raised when the adapter returns a structured `{ok: false, error: ...}` reply."""

    def __init__(
        self,
        code: str,
        message: str,
        request_id: int | None = None,
        detail: Any = None,
    ) -> None:
        self.code = code
        self.message = message
        self.request_id = request_id
        self.detail = detail
        super().__init__(f"[{code}] {message}")


class CallCancelled(BridgeCommandError):
    """A request that crossed the send boundary may already have taken effect."""

    def __init__(self, issued: bool = False):
        self.issued = issued
        super().__init__("CANCELLED", "Tool call cancelled")


class CallCancellation:
    """One MCP call. Only the worker owns the client, its buffer and close()."""

    def __init__(self, scope_cancelled: Callable[[], bool] | None = None) -> None:
        self.event = threading.Event()
        self._scope_cancelled = scope_cancelled
        self._lock = threading.Lock()
        self._inflight: socket.socket | None = None

    def check(self, *, issued: bool = False) -> None:
        if self.event.is_set() or (self._scope_cancelled and self._scope_cancelled()):
            self.event.set()
            raise CallCancelled(issued)

    def begin(self, sock: socket.socket) -> None:
        # Serialize committing this request to send with cancellation. Never
        # hold the lock across sendall/recv, which may need to be interrupted.
        with self._lock:
            self.check()
            self._inflight = sock

    def detach(self, sock: socket.socket) -> None:
        with self._lock:
            if self._inflight is sock:
                self._inflight = None

    def cancel(self) -> None:
        with self._lock:
            self.event.set()
            sock = self._inflight
            if isinstance(sock, socket.socket):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError as exc:
                    # A peer may already have closed the connection. The event
                    # still vetoes subsequent requests and the worker closes it.
                    logging.getLogger(__name__).debug("Cancel shutdown: %s", exc)


current_call: ContextVar[CallCancellation | None] = ContextVar("kr_call", default=None)


class KRBridgeClient:
    """Synchronous line-delimited JSON (NDJSON) client for 127.0.0.1:18770."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self._next_id = 1

    def connect(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
            self._recv_buf.clear()
        except OSError as exc:
            raise BridgeConnectionError(
                f"Failed to connect to KR bridge at {self.host}:{self.port}: {exc}"
            ) from exc

    def close(self) -> None:
        if self._sock is not None:
            if cancel := current_call.get():
                cancel.detach(self._sock)
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._recv_buf.clear()

    def __enter__(self) -> KRBridgeClient:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _read_line(self) -> str:
        if self._sock is None:
            raise BridgeConnectionError("Not connected to KR bridge")

        while True:
            nl_idx = self._recv_buf.find(b"\n")
            if nl_idx != -1:
                raw = bytes(self._recv_buf[:nl_idx])
                del self._recv_buf[: nl_idx + 1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    self.close()
                    raise BridgeProtocolError(f"Invalid UTF-8 in bridge response at byte {exc.start}") from exc

            if len(self._recv_buf) > MAX_LINE_BYTES:
                self.close()
                raise BridgeProtocolError("Incoming NDJSON line exceeded max buffer size")

            try:
                cancel = current_call.get()
                if cancel and isinstance(self._sock, socket.socket):
                    # On Windows shutdown can signal EOF to the peer without
                    # waking a timed recv on this end. Bound the wait even
                    # when the peer never replies or closes its half.
                    deadline = time.monotonic() + self.timeout
                    while True:
                        cancel.check(issued=True)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError()
                        if select.select([self._sock], [], [], min(remaining, 0.025))[0]:
                            break
                chunk = self._sock.recv(8192)
            except TimeoutError as exc:
                # A late reply would otherwise answer the next request.
                self.close()
                raise BridgeConnectionError(
                    f"Timed out waiting for response from {self.host}:{self.port}"
                ) from exc
            except OSError as exc:
                self.close()
                raise BridgeConnectionError(f"Socket recv failed: {exc}") from exc

            if not chunk:
                self.close()
                raise BridgeConnectionError("KR bridge closed the TCP connection")

            self._recv_buf.extend(chunk)

    def request(self, cmd: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one NDJSON command and return its `data` payload, raising on error."""
        cancel = current_call.get()
        if cancel:
            cancel.check()
        if self._sock is None:
            self.connect()
        sock = self._sock
        assert sock is not None

        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": req_id, "cmd": cmd}
        if params is not None:
            payload["params"] = params

        wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if cancel:
            cancel.begin(sock)
        try:
            return self._exchange(sock, wire, cmd, req_id)
        finally:
            if cancel:
                cancel.detach(sock)
                cancel.check(issued=True)

    def _exchange(self, sock: socket.socket, wire: bytes, cmd: str, req_id: int) -> dict[str, Any]:
        try:
            sock.sendall(wire)
        except OSError as exc:
            self.close()
            raise BridgeConnectionError(f"Socket send failed for cmd={cmd!r}: {exc}") from exc

        line = self._read_line()
        try:
            return self._parse_response(line, req_id)
        except BridgeProtocolError:
            # Never let a second, buffered line answer a later request.
            self.close()
            raise

    @staticmethod
    def _parse_response(line: str, req_id: int) -> dict[str, Any]:
        try:
            resp = json.loads(line)
        except (ValueError, RecursionError) as exc:
            raise BridgeProtocolError(f"Malformed JSON from bridge: {exc} (line={line[:200]!r})") from exc

        if not isinstance(resp, dict):
            raise BridgeProtocolError(f"Expected JSON object from bridge, got {type(resp).__name__}")

        resp_id = resp.get("id")
        if (resp_id is not None or resp.get("ok") is True) and (type(resp_id) is not int or resp_id != req_id):
            raise BridgeProtocolError(f"Mismatched response id: expected {req_id}, got {resp_id}")

        if resp.get("ok") is True:
            data = resp.get("data")
            if not isinstance(data, dict):
                raise BridgeProtocolError(f"Expected 'data' dict on ok reply, got {type(data).__name__}")
            return data

        err = resp.get("error")
        if resp.get("ok") is False and isinstance(err, dict):
            raise BridgeCommandError(
                code=str(err.get("code", "UNKNOWN_ERROR")),
                message=str(err.get("message", "Unknown bridge error")),
                request_id=resp_id,
                detail=err.get("detail"),
            )
        raise BridgeProtocolError(f"Bridge returned non-ok response without error dict: {resp!r}")

    def ping(self) -> dict[str, Any]:
        return self.request("ping")

    def get_state(self, allow_wave_peek: bool = False, *, tower_details: bool = False,
                  holder_id: str | int | None = None, poll_epoch: int | None = None,
                  cards_only: bool = False, order_probe: bool = False, purchase_probe: bool = False,
                  retreat_probe: bool | dict = False, reinforcement_probe: bool | dict = False) -> dict[str, Any]:
        params: dict[str, Any] = {"allow_wave_peek": bool(allow_wave_peek)}
        if order_probe:
            params["order_probe"] = True
        if purchase_probe:
            params["purchase_probe"] = True
        if retreat_probe:
            params["retreat_probe"] = retreat_probe
        if reinforcement_probe:
            params["reinforcement_probe"] = reinforcement_probe
        if poll_epoch is not None:
            params["poll_epoch"] = poll_epoch
        if tower_details:
            params["tower_details"] = True
            if cards_only:
                params["cards_only"] = True
            if holder_id is not None:
                params["holder_id"] = holder_id
        return self.request("get_state", params)

    def get_events(
        self, since_seq: int = 0, limit: int = 100, *, event_epoch: int | None = None, ack_seq: int | None = None
    ) -> dict[str, Any]:
        params = {"since_seq": int(since_seq), "limit": int(limit)}
        if event_epoch is not None:
            params["event_epoch"] = event_epoch
        if ack_seq is not None:
            params["ack_seq"] = ack_seq
        return self.request("get_events", params)

    def set_paused(self, paused: bool, *, pause_guard: dict | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"paused": bool(paused)}
        if pause_guard is not None:
            params["pause_guard"] = pause_guard
        return self.request("set_paused", params)

    def configure_auto_pause(
        self,
        *,
        enabled: bool | None = None,
        wave_start: bool | None = None,
        new_enemy_type: bool | None = None,
        leak_danger: bool | None = None,
        leak_danger_nodes: float | None = None,
        leak_critical_nodes: float | None = None,
        leak_danger_eta: float | None = None,
        leak_critical_eta: float | None = None,
        max_run_seconds: float | None = None,
        gold_threshold: float | None = None,
        hero_low_hp: float | None = None,
        hero_died: bool | None = None,
        hero_ready: bool | None = None,
        hero_level_up: bool | None = None,
        life_lost: bool | None = None,
        tower_blocked: bool | None = None,
        tower_destroyed: bool | None = None,
        next_wave_ready: bool | None = None,
        path_activated: bool | None = None,
        build_complete: bool | None = None,
        clear_last: bool = False,
    ) -> dict[str, Any]:
        settings = {
            "enabled": enabled,
            "wave_start": wave_start,
            "new_enemy_type": new_enemy_type,
            "leak_danger": leak_danger,
            "leak_danger_nodes": leak_danger_nodes,
            "leak_critical_nodes": leak_critical_nodes,
            "leak_danger_eta": leak_danger_eta,
            "leak_critical_eta": leak_critical_eta,
            "max_run_seconds": max_run_seconds,
            "gold_threshold": gold_threshold,
            "hero_low_hp": hero_low_hp,
            "hero_died": hero_died,
            "hero_ready": hero_ready,
            "hero_level_up": hero_level_up,
            "life_lost": life_lost,
            "tower_blocked": tower_blocked,
            "tower_destroyed": tower_destroyed,
            "next_wave_ready": next_wave_ready,
            "path_activated": path_activated,
            "build_complete": build_complete,
        }
        params: dict[str, Any] = {
            name: float(value) if name in PAUSE_THRESHOLDS else bool(value)
            for name, value in settings.items()
            if value is not None
        }
        if clear_last:
            params["clear_last"] = True
        return self.request("configure_auto_pause", params)

    @staticmethod
    def _tower_target_params(
        *, tower_id: int | None = None, holder_id: int | str | None = None
    ) -> dict[str, Any]:
        if tower_id is None and holder_id is None:
            raise ValueError("Must provide either 'tower_id' or 'holder_id'")
        params: dict[str, Any] = {}
        if tower_id is not None:
            params["tower_id"] = tower_id
        if holder_id is not None:
            params["holder_id"] = holder_id
        return params

    def build_tower(
        self,
        template: str,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        params["template"] = template
        return self.request("build_tower", params)

    def upgrade_tower(
        self,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
        template: str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        if template is not None:
            params["template"] = template
        return self.request("upgrade_tower", params)

    def buy_tower_power(
        self,
        power: str,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        params["power"] = power
        return self.request("buy_tower_power", params)

    def sell_tower(
        self,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        return self.request("sell_tower", params)

    def set_rally_point(
        self,
        x: float,
        y: float,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        params["x"] = float(x)
        params["y"] = float(y)
        return self.request("set_rally_point", params)

    def move_hero(
        self,
        x: float | None = None,
        y: float | None = None,
        *,
        hero_id: int | None = None,
        near_tower: str | int | None = None,
        offset: str | None = None,
        path_index: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if x is not None and y is not None:
            params["x"] = float(x)
            params["y"] = float(y)
        elif near_tower is not None:
            params["near_tower"] = near_tower
        else:
            raise ValueError("Must provide either '(x, y)' or 'near_tower'")
        if hero_id is not None:
            params["hero_id"] = hero_id
        if offset is not None:
            params["offset"] = offset
        if path_index is not None:
            params["path_index"] = path_index
        return self.request("move_hero", params)

    def cast_ability(
        self,
        ability_id: str | None = None,
        *,
        slot: int | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        if ability_id is None and slot is None:
            raise ValueError("Must provide either 'ability_id' or 'slot'")
        params: dict[str, Any] = {}
        if ability_id is not None:
            params["ability_id"] = ability_id
        if slot is not None:
            params["slot"] = int(slot)
        if x is not None:
            params["x"] = float(x)
        if y is not None:
            params["y"] = float(y)
        return self.request("cast_ability", params)

    def click_entity(
        self,
        *,
        entity_id: int | None = None,
        holder_id: int | str | None = None,
        tower_id: int | None = None,
        clicks: int = 1,
    ) -> dict[str, Any]:
        if entity_id is None and holder_id is None and tower_id is None:
            raise ValueError("Must provide 'entity_id', 'holder_id', or 'tower_id'")
        params: dict[str, Any] = {"clicks": int(clicks)}
        if entity_id is not None:
            params["entity_id"] = entity_id
        if holder_id is not None:
            params["holder_id"] = holder_id
        if tower_id is not None:
            params["tower_id"] = tower_id
        return self.request("click_entity", params)

    def buy_tower_soldier(
        self,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
        soldier: str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        if soldier is not None:
            params["soldier"] = soldier
        return self.request("buy_tower_soldier", params)

    def buy_tower_attack(
        self,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
        attack_index: int | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        if attack_index is not None:
            params["attack_index"] = int(attack_index)
        if x is not None:
            params["x"] = float(x)
        if y is not None:
            params["y"] = float(y)
        return self.request("buy_tower_attack", params)

    def point_tower(
        self,
        x: float,
        y: float,
        *,
        tower_id: int | None = None,
        holder_id: int | str | None = None,
    ) -> dict[str, Any]:
        params = self._tower_target_params(tower_id=tower_id, holder_id=holder_id)
        params["x"] = float(x)
        params["y"] = float(y)
        return self.request("point_tower", params)

    def send_next_wave(self) -> dict[str, Any]:
        return self.request("send_next_wave")

    def dismiss_notification(self, *, keep_paused: bool = True) -> dict[str, Any]:
        return self.request("dismiss_notification", {"keep_paused": bool(keep_paused)})

    def restart_level(self) -> dict[str, Any]:
        return self.request("restart_level")
