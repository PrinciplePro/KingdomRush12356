"""Stateful tactical session orchestrating bridge keepalive, blackbox attribution, notes, and 4 MCP operations."""

from __future__ import annotations

import threading
import time
from copy import deepcopy
from functools import wraps
from pathlib import Path
from time import sleep as _system_sleep
from typing import Any, Callable

from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import (
    BridgeCommandError,
    BridgeConnectionError,
    BridgeError,
    BridgeProtocolError,
    CallCancelled,
    DEFAULT_HOST,
    DEFAULT_PORT,
    KRBridgeClient,
    current_call,
)
from tactics.executor import Executor, StandingOrders, TowerUnblock, validate_orders
from tactics.notes import (
    NoteCorruptedError,
    append_adjustments,
    build_loadout_fingerprint,
    diff_loadout_against_note,
    load_note,
    note_for_loadout,
    update_note_from_analysis,
)
from tactics.positioning import rally_points
from tactics.purchases import PurchaseQueue
from tactics.reinforcements import Reinforcements
from tactics.retreat import HeroRetreat
from tactics.topology import (
    _build_sampled_paths,
    analyze_tower_topology,
    analyze_tower_upgrade_ranges,
    compute_enemy_clusters,
)
from tactics.visualizer import render_tactical_map

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_ACT_COMMANDS: frozenset[str] = frozenset(
    {
        "build_tower",
        "upgrade_tower",
        "buy_tower_power",
        "sell_tower",
        "set_rally_point",
        "move_hero",
        "cast_ability",
        "click_entity",
        "buy_tower_soldier",
        "buy_tower_attack",
        "point_tower",
        "send_next_wave",
        "dismiss_notification",
        "restart_level",
        "set_paused",
    }
)

# Every auto-pause event, and whether execute() listens to it by default.
PAUSE_EVENTS: dict[str, bool] = {
    "wave_start": True,
    "new_enemy_type": True,
    "leak_danger": True,
    "hero_died": True,
    "hero_ready": True,
    "hero_level_up": False,
    "life_lost": True,
    "tower_blocked": True,
    "tower_destroyed": True,
    "next_wave_ready": True,
    "path_activated": True,
    "build_complete": False,
}
VALID_PAUSE_ON_EVENTS: frozenset[str] = frozenset(PAUSE_EVENTS)
DEFAULT_PAUSE_ON_EVENTS: tuple[str, ...] = tuple(name for name, default in PAUSE_EVENTS.items() if default)

MAX_ACT_BATCH = 20
MAX_EXECUTE_SECONDS = 60.0

GAME_DIR_NAMES: dict[str, str] = {
    "kr1": "KR1",
    "kr2": "KR2 Frontiers",
    "kr3": "KR3 Origins",
}


def _exclusive(tool: Callable[..., Any]) -> Callable[..., Any]:
    """One call owns the socket, event cursor and recorder through final cleanup."""
    @wraps(tool)
    def wrapper(self: TacticalSession, *args: Any, **kwargs: Any) -> Any:
        cancel = current_call.get()
        if cancel:
            cancel.check()
        if not self._busy.acquire(blocking=False):
            raise BridgeCommandError("SESSION_BUSY", "Another tool call owns this tactical session")
        try:
            return tool(self, *args, **kwargs)
        finally:
            try:
                if cancel and cancel.event.is_set():
                    self._client.close()
                    self._save_unsettled_run()
            finally:
                self._busy.release()

    return wrapper


def _wait(seconds: float) -> None:
    cancel = current_call.get()
    if cancel:
        cancel.check()
    # An injected simulation clock advances its own monotonic time through
    # sleep(). Only replace a real wall-clock sleep with an interruptible wait.
    if cancel is None or time.sleep is not _system_sleep:
        time.sleep(seconds)
    elif cancel.event.wait(seconds):
        raise CallCancelled()


def _keep_run_on_error(tool: Callable[..., Any]) -> Callable[..., Any]:
    """Record an execute() cut short, and save the run once the game stops answering."""

    @wraps(tool)
    def wrapper(self: TacticalSession, *args: Any, **kwargs: Any) -> Any:
        try:
            return tool(self, *args, **kwargs)
        except Exception as exc:
            executor = kwargs.get("executor")
            if executor is None and not isinstance(exc, BridgeError):
                raise
            lost = isinstance(exc, BridgeConnectionError)
            config, self._running_config = self._running_config, None
            if config is not None and self._recorder is not None:
                self._recorder.record_execute(config, "connection_lost" if lost else "interrupted", None,
                                              settlement_pause=executor.interrupted_pause if executor else None)
            if lost:
                self._save_unsettled_run()
            raise

    return wrapper


class TacticalSession:
    """Manages one persistent bridge connection, run blackbox, dimension-isolated notes, and 4 semantic ops."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        data_dir: Path | str | None = None,
        timeout: float = 5.0,
        poll_interval: float = 0.12,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.poll_interval = poll_interval
        self._busy = threading.Lock()
        self._client = KRBridgeClient(host=host, port=port, timeout=timeout)

        self._base_data_dir: Path | None = Path(data_dir) if data_dir is not None else None
        self._active_game_id: str = "unknown"
        self.runs_dir, self.notes_dir, self.overlay_path = self._resolve_game_dirs(self._active_game_id)

        self._battle_key: tuple[Any, ...] | None = None
        self._recorder: BlackboxRecorder | None = None
        self._last_event_seq: int = 0
        self._outcome_finalized: bool = False
        self._last_attribution: dict[str, Any] | None = None
        self._running_config: dict[str, Any] | None = None  # execute() has unpaused, no stop recorded yet
        self._retry_reads = True

    @staticmethod
    def _sanitize_game_id(game_id: Any) -> str:
        raw = str(game_id or "unknown").strip().lower()
        cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-"))
        return cleaned or "unknown"

    def _resolve_game_dirs(self, game_id: str | None = None) -> tuple[Path, Path, Path]:
        gid = self._sanitize_game_id(game_id or self._active_game_id)
        if self._base_data_dir is not None:
            game_root = self._base_data_dir / GAME_DIR_NAMES.get(gid, gid)
            return (
                game_root / "runs",
                game_root / "notes",
                game_root / "latest_overlay.png",
            )
        return (
            REPO_ROOT / "runs" / gid,
            REPO_ROOT / "notes" / gid,
            REPO_ROOT / "runs" / gid / "latest_overlay.png",
        )

    def _sync_game_dirs(self, state: dict[str, Any]) -> None:
        gid = self._sanitize_game_id(state.get("game"))
        if gid != self._active_game_id:
            self._active_game_id = gid
        self.runs_dir, self.notes_dir, self.overlay_path = self._resolve_game_dirs(self._active_game_id)

    def close(self) -> None:
        with self._busy:
            try:
                self._save_unsettled_run()
            finally:
                self._client.close()

    def _call_bridge(self, fn_name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Retry reads only. A lost reply can mean a purchase already went through."""
        cancel = current_call.get()
        fn = getattr(self._client, fn_name)
        if cancel:
            cancel.check()
        try:
            result = fn(*args, **kwargs)
        except BridgeConnectionError:
            self._client.close()
            if cancel:
                cancel.check(issued=True)
            if not self._retry_reads or fn_name not in {"get_state", "get_events", "ping"}:
                raise
            result = fn(*args, **kwargs)
        if cancel:
            cancel.check(issued=True)
        return result

    def _control_write(self, fn_name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Account for interrupted execute controls outside the order loop."""
        try:
            return self._call_bridge(fn_name, *args, **kwargs)
        except CallCancelled as exc:
            if exc.issued and self._recorder is not None:
                cmd = args[0] if fn_name == "request" else fn_name
                params = {"paused": args[0]} if cmd == "set_paused" else {}
                self._recorder.record_action(cmd, params, ok=False, error_code="RECEIPT_UNAVAILABLE",
                                             result={"settlement": "unknown"})
            raise

    @staticmethod
    def _require_slot3(state: dict[str, Any]) -> None:
        slot = state.get("active_slot_idx")
        if slot == 3:
            return
        code = "NO_ACTIVE_SLOT" if slot is None else "SLOT_1_PROTECTED" if slot == 1 else "SLOT_3_REQUIRED"
        raise BridgeCommandError(code, f"Write blocked on slot {slot!r}. Select disposable Slot 3 first.")

    def _extract_battle_key(self, state: dict[str, Any]) -> tuple[Any, ...] | None:
        battle = state.get("battle")
        if not isinstance(battle, dict):
            return None
        return (
            str(state.get("game") or "unknown"),
            battle.get("level_idx"),
            battle.get("level_mode"),
            battle.get("level_difficulty"),
            state.get("event_epoch"),
        )

    def _reset_run_recorder(self, state: dict[str, Any]) -> None:
        self._sync_game_dirs(state)
        battle = state.get("battle") or {}
        self._battle_key = self._extract_battle_key(state)
        self._recorder = BlackboxRecorder(
            game_id=str(state.get("game") or "unknown"),
            level_idx=int(battle.get("level_idx") or 0),
            level_mode=int(battle.get("level_mode") or 1),
            level_difficulty=int(battle.get("level_difficulty") or 2),
            data_dir=self.runs_dir,
        )
        self._last_event_seq = 0
        self._outcome_finalized = False
        self._last_attribution = None

    def _save_unsettled_run(self) -> None:
        """Keep an unfinished run as evidence without counting an attempt. Repeats update the same file."""
        if self._recorder is None or self._outcome_finalized:
            return
        if self._recorder.outcome is not None:
            self._finalize_run()  # the event stream already delivered the result
        elif self._recorder.has_progress:
            self._recorder.save()

    def _finalize_run(self, *, adjustments: list[str] | None = None) -> dict[str, Any] | None:
        if self._recorder is None:
            return None
        if self._outcome_finalized:
            if adjustments:
                attribution = self._last_attribution or {}
                error = attribution.get("note_error")
                try:
                    saved = not error and attribution and append_adjustments(
                        self._recorder.key, attribution["attempt_id"], adjustments, data_dir=self.notes_dir,
                    )
                except NoteCorruptedError as exc:
                    error = exc.as_error()
                if error:
                    raise BridgeCommandError(
                        error["code"], f"Adjustments not saved, retry without them. {error['message']}",
                        detail={"path": error["path"]},
                    )
                if not saved:
                    raise BridgeCommandError("ATTEMPT_NOT_FOUND", "The finalized attempt is no longer retained")
            return self._last_attribution

        merged_adj = list(self._recorder.adjustments)
        if adjustments:
            merged_adj.extend(adjustments)

        run_path = self._recorder.save()
        analysis = self._recorder.analyze()
        _, note_dirs, _ = self._resolve_game_dirs(self._recorder.game_id)
        note_error: dict[str, Any] | None = None
        try:
            note, note_path = update_note_from_analysis(
                analysis,
                adjustments=merged_adj or None,
                data_dir=note_dirs,
            )
        except NoteCorruptedError as exc:
            # The run is on disk. Settle without the note instead of failing on every later call.
            note, note_path, note_error = {"attempts_count": None}, exc.path, exc.as_error()
            if merged_adj:
                note_error["unsaved_adjustments"] = merged_adj
        self._outcome_finalized = True
        self._last_attribution = {
            "attempt_id": note["attempts_count"],
            "outcome": analysis["outcome"],
            "stars": analysis["stars"],
            "lives_left": analysis["lives_left"],
            "total_lives_lost": analysis["total_lives_lost"],
            "root_causes": analysis["root_causes"],
            "diagnostics": analysis["diagnostics"],
            "leaks_by_wave": analysis["leaks_by_wave"],
            "leaks_by_path": analysis["leaks_by_path"],
            "resource_waste": analysis["resource_waste"],
            "run_file": str(run_path),
            "note_file": str(note_path),
        }
        if note_error:
            self._last_attribution["note_error"] = note_error
        return self._last_attribution

    def _read_events(self, state: dict[str, Any], cursor: int) -> list[dict[str, Any]]:
        """Drain from the last delivered seq. Never treat the high-water mark as an ACK."""
        epoch = state.get("event_epoch")
        stream = {"event_epoch": epoch} if epoch is not None else {}
        events: list[dict[str, Any]] = []
        last = int(state.get("event_seq") or 0)
        while True:
            page = self._call_bridge("get_events", since_seq=cursor, limit=200, **stream)
            if epoch is not None and page.get("event_epoch") != epoch:
                raise BridgeCommandError("BATTLE_CHANGED", "Event stream changed during retrieval")
            dropped = int(page.get("dropped_events") or page.get("dropped") or 0)
            if dropped:
                state["dropped_events"] = max(dropped, state.get("dropped_events", 0))
            rows = page.get("events") or []
            last = max(last, int(page.get("last_seq") or 0))
            if not rows and cursor < last:
                raise BridgeProtocolError(f"Empty event page at {cursor}, server advertises {last}")
            for ev in rows:
                seq = ev.get("seq")
                if not isinstance(seq, int) or seq <= cursor:
                    raise BridgeProtocolError(f"Invalid event seq {seq!r} after {cursor}")
                if seq != cursor + 1:
                    if seq != page.get("first_seq") and not (epoch is None and dropped and not events):
                        raise BridgeProtocolError(f"Event gap after {cursor}, received {seq}")
                    # Hard overflow or an explicit replay older than the retained history.
                    state["first_available_seq"] = seq
                cursor = seq
                events.append(ev)
            if cursor >= last:
                return events

    def _sync_state_and_events(
        self,
        *,
        allow_wave_peek: bool = False,
        since_event_seq: int | None = None,
        state: dict[str, Any] | None = None,
        execution: tuple[dict[str, Any], str] | None = None,
        settlement_pause: dict | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        if state is None:
            state = self._call_bridge("get_state", allow_wave_peek=allow_wave_peek)
        self._sync_game_dirs(state)
        key = self._extract_battle_key(state)
        state_event_seq = int(state.get("event_seq") or 0)

        changed = self._battle_key != key or state_event_seq < self._last_event_seq
        if changed and execution and self._recorder is not None:
            # A manual exit/restart during execute has no old-battle freeze frame.
            # Record the stop without taking the new map's state.
            self._recorder.record_execute(execution[0], "left_battle" if key is None else "battle_changed", None)
            execution = self._running_config = None
        if changed:
            self._save_unsettled_run()

        if key is None:
            self._battle_key = self._recorder = None
            self._last_event_seq = 0
            self._outcome_finalized = False
            self._last_attribution = None
        elif self._recorder is None or changed:
            self._reset_run_recorder(state)

        replay = since_event_seq is not None
        cursor = self._last_event_seq if since_event_seq is None else max(0, int(since_event_seq))
        # Always record in order, including when the first call is a partial replay.
        # The caller's offset filters its view only and cannot acknowledge anything.
        recorded = self._read_events(state, min(cursor, self._last_event_seq))
        new_events = [ev for ev in recorded if ev["seq"] > cursor] if replay else recorded

        attribution: dict[str, Any] | None = None
        if self._recorder is not None:
            battle = state.get("battle") or {}
            self._recorder.record_state(state)
            self._recorder.record_events(recorded)
            if execution:
                self._recorder.record_execute(*execution, state, settlement_pause=settlement_pause)
                self._running_config = None
            if not replay and new_events:
                delivered = new_events[-1]["seq"]
                if state.get("event_epoch") is not None:
                    self._call_bridge(
                        "get_events", since_seq=delivered, limit=0,
                        event_epoch=state["event_epoch"], ack_seq=delivered,
                    )
                # A foreign ACK can be denied while another connection owns
                # the stop. Keep the events deliverable on the next call.
                self._last_event_seq = delivered
            if battle.get("game_outcome") is not None and not self._outcome_finalized:
                attribution = self._finalize_run()

        return state, new_events, attribution

    def _load_current_note(self, state: dict[str, Any]) -> dict[str, Any] | None:
        battle = state.get("battle")
        if not isinstance(battle, dict) or battle.get("level_idx") is None:
            return None
        return load_note(
            str(state.get("game") or "unknown"),
            int(battle["level_idx"]),
            int(battle.get("level_mode") or 1),
            int(battle.get("level_difficulty") or 2),
            data_dir=self.notes_dir,
        )

    def _build_observe_payload(
        self,
        state: dict[str, Any],
        new_events: list[dict[str, Any]],
        attribution: dict[str, Any] | None,
        *,
        include_map: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], Path | None]:
        towers = state.get("towers") or []
        paths = state.get("paths") or []
        topo = analyze_tower_topology(towers, paths) if (towers or paths) else None
        note, note_error = None, None
        try:
            note = self._load_current_note(state)
        except NoteCorruptedError as exc:
            note_error = exc.as_error()
        digest = summarize_state(state, topology=topo, stage_note=note,
                                 actions=self._recorder.actions if self._recorder else None,
                                 opening_loadout=self._recorder.initial_loadout if self._recorder else None)
        digest["event_seq"] = self._last_event_seq
        digest["new_events"] = new_events
        for key in ("dropped_events", "first_available_seq"):
            if state.get(key):
                digest[key] = state[key]
        if note_error is not None:
            digest["note_error"] = note_error
        if attribution is not None:
            digest["attribution"] = attribution
        if extra:
            digest.update(extra)

        rendered_path: Path | None = None
        if include_map and (state.get("in_battle") or state.get("battle")):
            clusters = digest.get("strike_targets")
            meta = render_tactical_map(
                state,
                self.overlay_path,
                topology=topo,
                clusters=clusters,
                max_side=1024,
            )
            rendered_path = Path(meta["path"])
            digest["overlay"] = {
                "path": meta["path"],
                "width": meta["width"],
                "height": meta["height"],
                "bytes": meta["bytes"],
            }

        return digest, rendered_path

    # ------------------------------------------------------------------
    # Tool 1: observe
    # ------------------------------------------------------------------
    @_exclusive
    @_keep_run_on_error
    def observe(
        self,
        *,
        include_map: bool = False,
        since_event_seq: int | None = None,
    ) -> tuple[dict[str, Any], Path | None]:
        state, new_events, attribution = self._sync_state_and_events(
            allow_wave_peek=False,
            since_event_seq=since_event_seq,
        )
        return self._build_observe_payload(
            state,
            new_events,
            attribution,
            include_map=include_map,
        )

    # ------------------------------------------------------------------
    # Tool 2: inspect
    # ------------------------------------------------------------------
    @_exclusive
    @_keep_run_on_error
    def inspect(
        self,
        *,
        target: str = "topology",
        holder_id: str | int | None = None,
        allow_wave_peek: bool = False,
    ) -> dict[str, Any]:
        target_norm = str(target).strip().lower()
        if target_norm == "waves":
            if not allow_wave_peek:
                raise BridgeCommandError(
                    "WAVE_PEEK_DISABLED",
                    "Wave table peek is disabled by default (blind exploration mode). Pass allow_wave_peek=True explicitly.",
                )
            state, _, _ = self._sync_state_and_events(allow_wave_peek=True)
            if not state.get("battle"):
                raise BridgeCommandError("NOT_IN_BATTLE", "Cannot inspect waves outside a battle")
            return {
                "target": "waves",
                "level_idx": state["battle"].get("level_idx"),
                "waves_peek": state.get("waves_peek"),
            }

        snapshot = None
        if target_norm == "tower":
            if isinstance(holder_id, str) and holder_id.startswith(("T", "t")):
                holder_id = holder_id[1:]
            snapshot = self._call_bridge("get_state", allow_wave_peek=False, tower_details=True, holder_id=holder_id)
        state, _, attribution = self._sync_state_and_events(state=snapshot)

        if target_norm == "enemies":
            if self._recorder is None:
                raise BridgeCommandError("NO_ACTIVE_RUN", "No battle run recorded yet")
            return {"target": "enemies", "enemies": deepcopy(self._recorder.observed_enemies)}

        if target_norm == "topology":
            towers = state.get("towers") or []
            paths = state.get("paths") or []
            enemies = state.get("enemies") or []
            return {
                "target": "topology",
                "in_battle": bool(state.get("in_battle")),
                "topology": analyze_tower_topology(towers, paths),
                "enemy_clusters": compute_enemy_clusters(enemies, paths),
            }

        if target_norm == "tower":
            towers = state.get("towers") or []
            paths = state.get("paths") or []
            battle_gold = (state.get("battle") or {}).get("gold")
            topo = analyze_tower_topology(towers, paths)
            topo_map = topo.get("towers") or {}
            sampled_paths = _build_sampled_paths(paths)
            rallies = rally_points(towers)

            def public_tower(tower: dict[str, Any]) -> dict[str, Any]:
                # Only upgrade_analysis exposes the warnings reconciled with covered_paths.
                row = {k: v for k, v in tower.items() if k != "partial_paths"}
                for key in ("build_options", "upgrade_options"):
                    if row.get(key):
                        row[key] = [{k: v for k, v in opt.items() if k != "partial_paths"} for opt in row[key]]
                return row

            if holder_id is not None:
                hk = str(holder_id)
                found = next((t for t in towers if str(t.get("holder_id")) == hk), None)
                if found is None:
                    found = next((t for t in towers if str(t.get("id")) == hk), None)
                if found is None:
                    raise BridgeCommandError("INVALID_TARGET", f"Tower/holder not found: {holder_id}")
                return {
                    "target": "tower",
                    "tower": public_tower(found),
                    "topology": topo_map.get(str(found.get("holder_id"))),
                    "upgrade_analysis": analyze_tower_upgrade_ranges(
                        found,
                        paths,
                        gold=battle_gold,
                        sampled_paths=sampled_paths,
                        rallies=rallies,
                    ),
                }
            return {
                "target": "tower",
                "towers": [
                    {
                        **public_tower(t),
                        "topology": topo_map.get(str(t.get("holder_id"))),
                        "upgrade_analysis": analyze_tower_upgrade_ranges(
                            t,
                            paths,
                            gold=battle_gold,
                            sampled_paths=sampled_paths,
                            rallies=rallies,
                        ),
                    }
                    for t in towers
                ],
            }

        if target_norm == "loadout":
            if not state.get("battle"):
                raise BridgeCommandError("NOT_IN_BATTLE", "Cannot inspect loadout outside a battle")
            return {"target": "loadout", **build_loadout_report(state)}

        if target_norm == "notes":
            try:
                note = self._load_current_note(state)
            except NoteCorruptedError as exc:
                raise BridgeCommandError("NOTE_CORRUPTED", str(exc), detail={"path": str(exc.path)}) from exc
            if note is None:
                raise BridgeCommandError("NOT_IN_BATTLE", "Enter a stage to inspect its dimension-isolated notes")
            opening = self._recorder.initial_loadout if self._recorder else None
            cur_loadout = opening or build_loadout_fingerprint(state)
            out_notes = {"target": "notes", "note": note_for_loadout(note, cur_loadout)}
            loadout_changed = diff_loadout_against_note(note, cur_loadout)
            if loadout_changed is not None:
                out_notes["loadout_changed"] = loadout_changed
            return out_notes

        if target_norm == "blackbox":
            if self._recorder is None:
                raise BridgeCommandError("NO_ACTIVE_RUN", "No battle run recorded yet")
            return {
                "target": "blackbox",
                "analysis": self._recorder.analyze(),
                "action_count": len(self._recorder.actions),
                "event_count": len(self._recorder.events),
                "finalized": self._outcome_finalized,
                "attribution": attribution or self._last_attribution,
            }

        raise BridgeCommandError(
            "INVALID_INSPECT_TARGET",
            f"Unsupported inspect target={target!r}; choose from 'topology', 'tower', 'enemies', 'loadout', 'notes', 'blackbox', 'waves'",
        )

    # ------------------------------------------------------------------
    # Tool 3: act (Fail-Fast single or batch native write orders)
    # ------------------------------------------------------------------
    def _wait_after_restart(
        self,
        *,
        pre_tick: int | None = None,
        pre_wave: int | None = None,
        pre_epoch: int | None = None,
        timeout_sec: float = 6.0,
    ) -> dict[str, Any]:
        start_wall = time.monotonic()
        deadline = start_wall + timeout_sec
        while time.monotonic() < deadline:
            _wait(0.15)
            st = self._call_bridge("get_state", allow_wave_peek=False)
            battle = st.get("battle") or {}
            if not st.get("in_battle") or battle.get("game_outcome") is not None:
                continue
            wave_now = int(battle.get("wave_group_number") or 0)
            tick_now = int(battle.get("tick") or 0)
            if wave_now != 0:
                continue
            # Ensure deferred 1-frame restart has actually rolled back state when restarting from Wave 0
            restarted_ok = (
                (pre_wave is not None and pre_wave > 0)
                or (pre_tick is not None and pre_tick > 0 and tick_now < pre_tick)
                or (pre_tick is None or pre_tick <= 30) and (time.monotonic() - start_wall >= 0.3)
            )
            if pre_epoch is not None:
                restarted_ok = st.get("event_epoch") is not None and st["event_epoch"] != pre_epoch
            if restarted_ok:
                self._reset_run_recorder(st)
                self._recorder.record_state(st)
                return st
        raise BridgeConnectionError("Timed out waiting for level to reload after restart_level")

    def _legacy_receipt(self, gold_before: int | None) -> dict[str, Any]:
        """Older bridges lack an inline receipt. Sample again after each command."""
        after = self._call_bridge("get_state", allow_wave_peek=False).get("battle") or {}
        return {
            "gold_before": gold_before, "gold_after": after.get("gold"), "tick": after.get("tick"),
            "tick_ts": after.get("tick_ts"), "wave": after.get("wave_group_number"),
        }

    def _unknown_action(self, cmd: str, params: dict, gold_before: int | None) -> None:
        if self._recorder is not None:
            self._recorder.record_action(
                cmd, params, ok=False, error_code="RECEIPT_UNAVAILABLE",
                receipt={"gold_before": gold_before}, result={"settlement": "unknown"},
            )
            if self._outcome_finalized and cmd == "restart_level":
                self._recorder.save()  # Update the same attempt, as for a confirmed restart.

    def _wait_after_dismiss_notification(self, *, timeout_sec: float = 1.5) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        last_state: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _wait(0.05)
            st = self._call_bridge("get_state", allow_wave_peek=False)
            last_state = st
            if not st.get("notification_open"):
                return st
        return last_state

    @_exclusive
    @_keep_run_on_error
    def act(
        self,
        orders: list[dict[str, Any]],
        *,
        adjustments: list[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(orders, list) or len(orders) == 0:
            raise BridgeCommandError("INVALID_PARAMS", "Field 'orders' must be a non-empty list")
        if len(orders) > MAX_ACT_BATCH:
            raise BridgeCommandError("INVALID_PARAMS", f"Too many orders in one act() call (max {MAX_ACT_BATCH})")

        # Validate entire batch against strict semantic allowlist BEFORE executing anything
        for idx, order in enumerate(orders):
            if not isinstance(order, dict) or not isinstance(order.get("cmd"), str):
                raise BridgeCommandError("INVALID_PARAMS", f"Order #{idx} must be an object with string field 'cmd'")
            cmd = order["cmd"]
            if isinstance(order.get("pause_guard"), dict) and "retreat" in order["pause_guard"]:
                raise BridgeCommandError("INVALID_PARAMS", "A retreat guard is private to execute()")
            if ("pause_guard" in order and order["cmd"] == "cast_ability"
                    or isinstance(order.get("pause_guard"), dict) and "reinforcements" in order["pause_guard"]):
                raise BridgeCommandError("INVALID_PARAMS", "A reinforcement guard is private to execute()")
            if cmd not in ALLOWED_ACT_COMMANDS:
                raise BridgeCommandError(
                    "DISALLOWED_COMMAND",
                    f"Order #{idx} command {cmd!r} is not allowed in gameplay MCP",
                )

        # A power receipt contains the new rank, but only the cold card supplies
        # its first cooldown. Reuse preflight without expanding ordinary observe.
        purchases = [o for o in orders if o["cmd"] == "buy_tower_power"]
        details: dict[str, Any] = {"tower_details": True, "cards_only": True} if purchases else {}
        if len(purchases) == 1:
            details["holder_id"] = purchases[0].get("tower_id", purchases[0].get("holder_id"))
        st_pre = self._call_bridge("get_state", allow_wave_peek=False, **details)
        self._require_slot3(st_pre)
        self._sync_state_and_events(state=st_pre)
        gold_before = (st_pre.get("battle") or {}).get("gold")
        if adjustments and self._recorder is not None:
            if self._outcome_finalized:
                self._finalize_run(adjustments=adjustments)
            else:
                self._recorder.adjustments.extend(adjustments)

        results: list[dict[str, Any]] = []
        attribution_on_restart: dict[str, Any] | None = None

        for idx, order in enumerate(orders):
            cmd = str(order["cmd"])
            params = {k: v for k, v in order.items() if k != "cmd"}
            if cmd == "restart_level" and idx:
                st_pre, _, _ = self._sync_state_and_events()
                self._require_slot3(st_pre)
            try:
                resp = self._call_bridge("request", cmd, params if params else None)
            except (BridgeConnectionError, BridgeProtocolError, CallCancelled) as exc:
                if not isinstance(exc, CallCancelled) or exc.issued:
                    self._unknown_action(cmd, params, gold_before)
                raise
            except BridgeCommandError as exc:
                detail = dict(exc.detail) if isinstance(exc.detail, dict) else exc.detail
                receipt = detail.pop("receipt", {}) if isinstance(detail, dict) else {}
                if not receipt:
                    receipt = self._legacy_receipt(gold_before)
                if self._recorder is not None:
                    self._recorder.record_action(cmd, params, ok=False, error_code=exc.code, receipt=receipt)
                return {
                    "ok": False,
                    "executed_count": len(results),
                    "total_orders": len(orders),
                    "failed_step": idx,
                    "failed_cmd": cmd,
                    "error": {"code": exc.code, "message": exc.message, "detail": detail},
                    "gold": receipt.get("gold_after"),
                    "results": results,
                }

            receipt = resp.pop("receipt", None)
            if not receipt and cmd != "restart_level":
                try:
                    receipt = self._legacy_receipt(gold_before)
                except CallCancelled:
                    self._unknown_action(cmd, params, gold_before)
                    raise
            if self._recorder is not None:
                self._recorder.record_action(cmd, params, ok=True, receipt=receipt, result=resp)
            if receipt:
                gold_before = receipt.get("gold_after")

            results.append({"step": idx, "cmd": cmd, "data": resp})

            if cmd == "dismiss_notification" and resp.get("notification_open"):
                st_closed = self._wait_after_dismiss_notification()
                results[-1]["data"]["notification_open"] = bool(st_closed.get("notification_open"))
                results[-1]["data"]["paused"] = bool(st_closed.get("paused"))

            if cmd == "restart_level":
                if self._recorder is not None:
                    if self._outcome_finalized:
                        self._recorder.save()  # add the restart receipt without counting another attempt
                    else:
                        attribution_on_restart = self._finalize_run()
                before = st_pre.get("battle") or {}
                st_fresh = self._wait_after_restart(
                    pre_tick=before.get("tick"), pre_wave=before.get("wave_group_number"),
                    pre_epoch=st_pre.get("event_epoch"),
                )
                if idx + 1 < len(orders):
                    self._require_slot3(st_fresh)
                gold_before = (st_fresh.get("battle") or {}).get("gold")
                results[-1]["restarted_battle"] = {
                    "level_idx": (st_fresh.get("battle") or {}).get("level_idx"),
                    "wave": (st_fresh.get("battle") or {}).get("wave_group_number"),
                    "gold": (st_fresh.get("battle") or {}).get("gold"),
                    "lives": (st_fresh.get("battle") or {}).get("lives"),
                    "notification_open": bool(st_fresh.get("notification_open")),
                }
                if attribution_on_restart is not None:
                    results[-1]["previous_run_attribution"] = attribution_on_restart

        # Pull fresh compact battle numbers after batch completes
        st_after, _, _ = self._sync_state_and_events(allow_wave_peek=False)
        battle_after = st_after.get("battle") or {}
        return {
            "ok": True,
            "executed_count": len(results),
            "total_orders": len(orders),
            "gold": battle_after.get("gold"),
            "lives": battle_after.get("lives"),
            "wave": battle_after.get("wave_group_number"),
            "tick": battle_after.get("tick"),
            "paused": bool(st_after.get("paused")),
            "notification_open": bool(st_after.get("notification_open")),
            "results": results,
        }

    # ------------------------------------------------------------------
    # Tool 4: execute (auto-pause + unpause + bounded watchdog wait -> fresh observe digest)
    # ------------------------------------------------------------------
    @staticmethod
    def _check_execute_args(
        max_sec: float,
        triggers: list[str],
        *,
        gold_trigger: int | None,
        hero_low_hp: float | None,
        leak_thresholds: dict[str, float | None],
    ) -> None:
        if max_sec <= 0 or max_sec > MAX_EXECUTE_SECONDS:
            raise BridgeCommandError(
                "INVALID_PARAMS",
                f"max_seconds must be in (0, {MAX_EXECUTE_SECONDS}], got {max_sec}",
            )
        unknown_triggers = [t for t in triggers if t not in VALID_PAUSE_ON_EVENTS]
        if unknown_triggers:
            raise BridgeCommandError(
                "INVALID_PARAMS",
                f"Unknown pause_on event(s): {unknown_triggers}. Allowed: {sorted(VALID_PAUSE_ON_EVENTS)}",
            )
        if gold_trigger is not None and gold_trigger < 0:
            raise BridgeCommandError("INVALID_PARAMS", "gold_trigger must be >= 0")
        if hero_low_hp is not None and not (0.0 <= hero_low_hp < 1.0):
            raise BridgeCommandError("INVALID_PARAMS", "hero_low_hp must be in [0, 1)")
        for name, value in leak_thresholds.items():
            if value is not None and value < 0:
                raise BridgeCommandError("INVALID_PARAMS", f"{name} must be >= 0")

    def _arm_auto_pause(
        self,
        max_sec: float,
        triggers: list[str],
        *,
        gold_trigger: int | None,
        hero_low_hp: float | None,
        leak_thresholds: dict[str, float | None],
        guard_epoch: int | None = None,
        queue_guard: dict | None = None,
    ) -> dict[str, Any]:
        """Configure the bridge and return the settings to record with the run."""
        # ETA overrides apply to this advance only. Preserve the old explicit
        # opt-out (critical ETA 0 alone means node-only alerts).
        critical = leak_thresholds["leak_critical_eta"]
        warning = leak_thresholds["leak_danger_eta"]
        if warning is None:
            warning = 0.0 if critical == 0 else 5.0
        options = dict(
            enabled=True,
            **{name: name in triggers for name in PAUSE_EVENTS},
            leak_danger_nodes=leak_thresholds["leak_danger_nodes"],
            leak_critical_nodes=leak_thresholds["leak_critical_nodes"],
            leak_danger_eta=warning,
            leak_critical_eta=critical if critical is not None else 2.0,
            max_run_seconds=max_sec,
            gold_threshold=float(gold_trigger) if gold_trigger is not None else 0.0,
            hero_low_hp=float(hero_low_hp) if hero_low_hp is not None else 0.0,
            clear_last=True,
        )
        if guard_epoch is None:
            configured = self._control_write("configure_auto_pause", **options)
        else:
            # The epoch is a one-shot precondition, never a persistent pause switch.
            params = {key: value for key, value in options.items() if value is not None}
            if queue_guard:
                params["queue_guard"] = queue_guard
                params["clear_last"] = not queue_guard.get("take_block")
            configured = self._control_write("request", "configure_auto_pause", {**params, "guard_epoch": guard_epoch})
            if configured.get("guarded_pause") is not True:
                raise BridgeCommandError("GUARD_UNAVAILABLE", "Reload the Lua bridge before using standing orders")
        effective = configured.get("auto_pause_config") or {}
        config = {
            "max_seconds": max_sec, "pause_on": triggers, "gold_trigger": gold_trigger,
            "hero_low_hp": hero_low_hp, **leak_thresholds,
        }
        # Omitted node thresholds persist in Lua. Keep their effective values as well.
        for name in leak_thresholds:
            if name in effective and effective[name] != config[name]:
                config.setdefault("effective", {})[name] = effective[name]
        return config

    def _stop_reason(self, st: dict[str, Any]) -> str | None:
        """Why this frame ends the advance, most urgent first. None while the battle runs on."""
        if (st.get("battle") or {}).get("game_outcome") is not None:
            return "game_outcome"
        for popup in ("pause_menu_open", "notification_open"):
            if st.get(popup):
                return popup
        if not st.get("in_battle"):
            return "left_battle"
        if self._extract_battle_key(st) != self._battle_key:
            return "battle_changed"
        return None

    def _wait_for_stop(self, deadline: float, *, started_gui_hidden: bool, poll_epoch: int | None,
                       order_probe: bool = False, purchase_probe: bool = False, retreat_probe: bool = False,
                       reinforcement_probe: bool = False) -> tuple[dict[str, Any], str]:
        """Poll until the battle stops. Always returns the frame that stopped it."""
        probe = {"purchase_probe": True} if purchase_probe else {}
        if order_probe:
            probe["order_probe"] = True
        if retreat_probe:
            probe["retreat_probe"] = True
        if reinforcement_probe:
            probe["reinforcement_probe"] = True
        while time.monotonic() < deadline:
            _wait(self.poll_interval)
            st = self._call_bridge("get_state", allow_wave_peek=False, poll_epoch=poll_epoch, **probe)
            reason = self._stop_reason(st)
            if reason is not None:
                return st, reason
            if self._running_config and "standing_orders" in self._running_config:
                self._require_slot3(st)
                if st.get("event_seq", 0) < self._last_event_seq:
                    return st, "battle_changed"
            if self._recorder is not None:
                self._recorder.record_poll(st)
            if started_gui_hidden and not st.get("gui_hidden"):
                self._require_slot3(st)
                self._control_write("set_paused", True)
                return self._call_bridge("get_state", allow_wave_peek=False), "cutscene_ended"
            if st.get("paused") is True:
                lap = st.get("last_auto_pause")
                return st, str(lap.get("reason")) if isinstance(lap, dict) and lap.get("reason") else "paused"

        st = self._call_bridge("get_state", allow_wave_peek=False)
        self._require_slot3(st)
        if probe and (st.get("paused") or self._stop_reason(st)):
            return st, "watchdog_timeout"
        if st.get("in_battle") and self._extract_battle_key(st) == self._battle_key:
            self._control_write("set_paused", True)
            st = self._call_bridge("get_state", allow_wave_peek=False)
        return st, "watchdog_timeout"

    def _order_write(self, executor: Executor, state: dict, cmd: str, params: dict) -> dict | None:
        """Send exactly once. Even a lost reply belongs in the blackbox."""
        self._require_slot3(state)
        response = fresh = None
        guard = params["pause_guard"]
        purchase = cmd in ("build_tower", "upgrade_tower", "buy_tower_power")
        move = cmd == "move_hero"
        cast = cmd == "cast_ability"
        # A failed response can follow a real debit, rally or cast. Only a
        # native pre-write rejection or the complete confirmation path resolves it.
        confirmed = rejected = unsent = False
        error = "RECEIPT_UNAVAILABLE"
        try:
            if cmd == "set_paused":
                response = self._call_bridge("set_paused", False, pause_guard=guard)
            else:
                response = self._call_bridge("request", cmd, params)
            error = "UNSETTLED"
            executor.accept(cmd, response)
            if purchase or move or cast:
                fresh = self._call_bridge("get_state", allow_wave_peek=False, **executor.probe())
                self._require_slot3(fresh)
                if self._extract_battle_key(fresh) != self._battle_key:
                    if cast:
                        raise BridgeCommandError(error, "Battle changed while confirming reinforcements")
                    return fresh
                if move:
                    executor.confirm_move(fresh)
                elif cast:
                    executor.confirm_cast(fresh)
                else:
                    executor.confirm_purchase(fresh, response)
            confirmed = True
            return fresh
        except CallCancelled as exc:
            # Cancellation of the confirmation read still leaves the preceding
            # write unresolved, even if the read never reached the socket.
            unsent = response is None and not exc.issued
            raise
        except BridgeCommandError as exc:
            error = exc.code
            if response is None and isinstance(exc.detail, dict):
                response = exc.detail
                rejected = exc.request_id is not None and response.get("write_rejected") is True
                executor.note_conflicts(response.get("receipt"))
            raise
        except (BridgeConnectionError, BridgeProtocolError):
            if response is None:
                executor.handoff = error
            raise
        finally:
            response = response or {}
            if not confirmed and not rejected and not unsent:
                response = {**response, "settlement": "unknown"}
                if purchase:
                    executor.queue.unconfirmed = True
                    response["head_unconfirmed"] = True
                elif move:
                    executor.retreat.unconfirmed = True
                    response["move_unconfirmed"] = True
                elif cast:
                    executor.reinforcements.unconfirmed = True
                    response["cast_unconfirmed"] = True
            if not unsent and self._recorder is not None:
                receipt = response.get("receipt")
                recorded = {k: v for k, v in params.items() if k != "pause_guard"}
                trigger = state["last_auto_pause"]
                if guard.get("other_pause_reasons"):
                    trigger = dict(trigger, other_pause_reasons=guard["other_pause_reasons"])
                if move:
                    trigger = dict(trigger, reason="hero_low_hp", tick=executor.retreat.hit["tick"],
                                   pause_reason=trigger["reason"], pause_tick=trigger["tick"])
                if cast:
                    trigger = dict(trigger, reason="reinforcements_ready", tick=executor.reinforcements.hit["tick"],
                                   pause_reason=trigger["reason"], pause_tick=trigger["tick"],
                                   reinforcement_hit=executor.reinforcements.hit)
                if cmd == "set_paused" and (executor.queue or executor.retreat or executor.reinforcements):
                    for key in ("gold_threshold", "build_complete", "borrow_build", "max_run_seconds"):
                        if key in guard:
                            recorded[key] = guard[key]
                if purchase:
                    response = {**response, "expected_cost": guard["head"]["price"]}
                self._recorder.record_action(
                    cmd, recorded,
                    ok=confirmed, tick=state["battle"]["tick"], wave=state["battle"].get("wave_group_number"),
                    error_code=None if confirmed else error, receipt=receipt if isinstance(receipt, dict) else None,
                    result=response, trigger=trigger,
                )

    def _advance_to_stop(
        self, deadline: float, initial: dict, executor: Executor | None,
    ) -> tuple[dict, str]:
        probe = executor.probe() if executor else {}
        while True:
            state, reason = self._wait_for_stop(
                deadline, started_gui_hidden=bool(initial.get("gui_hidden")), poll_epoch=initial.get("event_epoch"),
                **probe,
            )
            if executor is None:
                return state, reason
            cold = False
            while True:
                terminal = self._stop_reason(state)
                if terminal or reason in ("watchdog_timeout", "cutscene_ended"):
                    return state, terminal or reason
                self._require_slot3(state)
                if state.get("event_seq", 0) < self._last_event_seq:
                    return state, "battle_changed"
                if time.monotonic() >= deadline:
                    return state, "watchdog_timeout"
                step = executor.next_step(state, reason)
                if step is None:
                    # Never use a stale primary alarm as this call's decision.
                    if executor.handoff == "stale_pause" and reason != "paused":
                        return state, "stale_pause"
                    return state, reason
                if step[0] == "buy_tower_power" and not cold:
                    # Re-enter all the stop and quote checks with the targeted card.
                    state = self._call_bridge("get_state", allow_wave_peek=False, tower_details=True,
                                              cards_only=True, holder_id=step[1]["holder_id"], **probe)
                    cold = True
                    continue
                if cold and self._recorder is not None:
                    self._recorder.record_poll(state)
                cold = False
                if time.monotonic() >= deadline:
                    return state, "watchdog_timeout"
                fresh = self._order_write(executor, state, *step)
                if step[0] == "set_paused":
                    break
                # Preserve the caller's event cursor until the actual handoff.
                state = fresh or self._call_bridge("get_state", allow_wave_peek=False, **probe)

    @_exclusive
    def execute(
        self,
        *,
        max_seconds: float = 8.0,
        pause_on: list[str] | None = None,
        gold_trigger: int | None = None,
        hero_low_hp: float | None = None,
        leak_danger_nodes: float | None = None,
        leak_critical_nodes: float | None = None,
        leak_danger_eta: float | None = None,
        leak_critical_eta: float | None = None,
        include_map: bool = False,
        watchdog_override: float | None = None,
        standing_orders: StandingOrders | None = None,
    ) -> tuple[dict[str, Any], Path | None]:
        max_sec = float(max_seconds)
        triggers = list(DEFAULT_PAUSE_ON_EVENTS) if pause_on is None else [str(x) for x in pause_on]
        settings: dict[str, Any] = {
            "gold_trigger": gold_trigger,
            "hero_low_hp": hero_low_hp,
            "leak_thresholds": {
                "leak_danger_nodes": leak_danger_nodes,
                "leak_critical_nodes": leak_critical_nodes,
                "leak_danger_eta": leak_danger_eta,
                "leak_critical_eta": leak_critical_eta,
            },
        }
        orders = validate_orders(standing_orders)
        queue = next((o for o in orders or () if isinstance(o, PurchaseQueue)), None)
        if queue and gold_trigger is not None:
            raise BridgeCommandError("INVALID_PARAMS", "purchase_queue cannot be combined with gold_trigger")
        retreat = next((o for o in orders or () if isinstance(o, HeroRetreat)), None)
        reinforcements = next((o for o in orders or () if isinstance(o, Reinforcements)), None)
        if retreat and hero_low_hp is not None:
            raise BridgeCommandError("INVALID_PARAMS", "hero_retreat cannot be combined with hero_low_hp")
        if retreat or reinforcements:
            required = {"hero_died", "hero_ready", "leak_danger", "life_lost", "tower_blocked", "tower_destroyed"}
            if not required.issubset(triggers):
                kind = "hero_retreat" if retreat else "reinforcements"
                raise BridgeCommandError("INVALID_PARAMS", f"{kind} requires pause_on events {sorted(required)}")
        self._check_execute_args(max_sec, triggers, **settings)
        if orders is None:
            return self._advance(max_sec, triggers, settings, include_map, watchdog_override, None)
        unblock = next((o for o in orders if isinstance(o, TowerUnblock)), None)
        if not 0 < max_sec <= MAX_EXECUTE_SECONDS:
            raise BridgeCommandError("INVALID_PARAMS", "Standing orders require a finite time budget")
        if unblock and "tower_blocked" not in triggers:
            raise BridgeCommandError("INVALID_PARAMS", "tower_unblock requires tower_blocked and a finite time budget")
        executor = Executor(unblock, queue, build_complete="build_complete" in triggers, retreat=retreat,
                            reinforcements=reinforcements)
        # A reconnect may be a different process even with the same numeric epoch.
        self._retry_reads = False
        completed = False
        try:
            result = self._advance(max_sec, triggers, settings, include_map, watchdog_override, executor=executor)
            completed = True
            return result
        except BridgeError as exc:
            if isinstance(exc, BridgeCommandError):
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                exc.detail = {**detail, "standing_orders": executor.report(exc.code)}
                raise
            code = "CONNECTION_LOST" if isinstance(exc, BridgeConnectionError) else "BRIDGE_ERROR"
            if executor.handoff == "RECEIPT_UNAVAILABLE":
                code = executor.handoff
            raise BridgeCommandError(code, str(exc), detail={"standing_orders": executor.report(code)}) from exc
        finally:
            self._retry_reads = True
            if not completed:
                # An exceptional exit can skip the event drain for any private watch.
                self._running_config = None
                self._client.close()

    @_keep_run_on_error
    def _advance(
        self, max_sec: float, triggers: list[str], settings: dict, include_map: bool,
        watchdog_override: float | None, executor: Executor | None,
    ) -> tuple[dict[str, Any], Path | None]:

        # Pre-flight battle gate check
        probe = executor.probe(initial=True) if executor else {}
        st_pre = self._call_bridge("get_state", allow_wave_peek=False, **probe)
        self._require_slot3(st_pre)
        st_pre, events_pre, attr_pre = self._sync_state_and_events(state=st_pre)
        if not st_pre.get("in_battle") or (executor and (st_pre.get("battle") or {}).get("game_outcome") is not None):
            if (st_pre.get("battle") or {}).get("game_outcome") is not None:
                extra = {"stop_reason": "game_outcome"}
                if executor:
                    extra["standing_orders"] = executor.report("game_outcome")
                return self._build_observe_payload(
                    st_pre,
                    [],
                    attr_pre or self._last_attribution,
                    include_map=include_map,
                    extra=extra,
                )
            raise BridgeCommandError("NOT_IN_BATTLE", "Cannot execute() outside an active battle")
        if st_pre.get("pause_menu_open"):
            raise BridgeCommandError("PAUSE_MENU_OPEN", "Native ESC pause menu is open; close it before execute()")
        if st_pre.get("notification_open"):
            raise BridgeCommandError("NOTIFICATION_OPEN", "In-game notification/tutorial popup is open; dismiss it first")

        epoch = st_pre.get("event_epoch")
        if executor:
            if type(epoch) is not int:
                raise BridgeCommandError("GUARD_UNAVAILABLE", "Missing battle epoch")
            settings["guard_epoch"] = epoch
            initial_guard = executor.initial_guard(st_pre, max_sec)
            if isinstance(initial_guard, str):
                return self._build_observe_payload(
                    st_pre, events_pre, attr_pre, include_map=include_map,
                    extra={"stop_reason": initial_guard, "standing_orders": executor.report(initial_guard)},
                )
            prior = st_pre.get("last_auto_pause") or {}
            settings["queue_guard"] = dict(
                initial_guard, previous_reason=prior.get("reason"), previous_tick=prior.get("tick"),
                previous_others=st_pre.get("other_pause_reasons") or [],
            )
            start_wall = time.monotonic()
        watchdog_sec = (float(watchdog_override) if watchdog_override is not None
                        else max(15.0, max_sec * 2.0 + 10.0))
        config = self._arm_auto_pause(max_sec, triggers, **settings)
        self._running_config = config
        if executor:
            config["standing_orders"] = [executor.unblock.model_dump()] if executor.unblock else []
            if executor.queue:
                config["standing_orders"].append(dict(type="purchase_queue", items=executor.queue.remaining(),
                                                       reserve_gold=executor.queue.order.reserve_gold))
            if executor.retreat:
                config["standing_orders"].append(executor.retreat.spec)
            if executor.reinforcements:
                config["standing_orders"].append(executor.reinforcements.spec)
            self._require_slot3(st_pre)
            if not initial_guard.get("take_block"):
                if time.monotonic() >= start_wall + watchdog_sec:
                    raise BridgeCommandError("WATCHDOG_TIMEOUT", "Watchdog expired before initial advance")
                try:
                    started = self._control_write("set_paused", False, pause_guard=initial_guard)
                except BridgeCommandError as exc:
                    if isinstance(exc.detail, dict):
                        executor.note_conflicts(exc.detail)
                        executor.note_conflicts(exc.detail.get("receipt"))
                    raise
                except (BridgeConnectionError, BridgeProtocolError):
                    executor.handoff = "RECEIPT_UNAVAILABLE"
                    raise
                executor.start(started, max_sec)
        else:
            self._control_write("set_paused", False)
            start_wall = time.monotonic()

        st, stop_reason = self._advance_to_stop(start_wall + watchdog_sec, st_pre, executor)
        extra = {"standing_orders": executor.report(stop_reason)} if executor else {}

        # Capture the actual stop frame before finalization, including the last execute().
        st_final, new_events, attribution = self._sync_state_and_events(
            state=st, execution=(config, stop_reason),
            settlement_pause=executor.settlement_pause(st) if executor else None,
        )
        if executor and initial_guard.get("take_block") and st_final.get("event_epoch") == epoch:
            new_events = events_pre + new_events
        if stop_reason == "pause_menu_open":
            raise BridgeCommandError("PAUSE_MENU_OPEN", "Native ESC pause menu opened during execute()")
        if stop_reason == "watchdog_timeout":
            raise BridgeCommandError(
                "WATCHDOG_TIMEOUT",
                f"execute() exceeded wall-clock watchdog ({watchdog_sec:.1f}s) without auto-pause or outcome",
            )

        elapsed_wall = round(time.monotonic() - start_wall, 2)

        return self._build_observe_payload(
            st_final,
            new_events,
            attribution or (self._last_attribution if stop_reason == "game_outcome" else None),
            include_map=include_map,
            extra={
                "stop_reason": stop_reason,
                "elapsed_wall_seconds": elapsed_wall,
                **extra,
            },
        )
