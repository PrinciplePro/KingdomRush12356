"""Stateful tactical session orchestrating bridge keepalive, blackbox attribution, notes, and 4 MCP operations."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from tactics.advisor import build_loadout_report, summarize_state
from tactics.blackbox import BlackboxRecorder
from tactics.bridge_client import (
    BridgeCommandError,
    BridgeConnectionError,
    BridgeError,
    DEFAULT_HOST,
    DEFAULT_PORT,
    KRBridgeClient,
)
from tactics.notes import (
    build_loadout_fingerprint,
    diff_loadout_against_note,
    load_note,
    update_note_from_analysis,
)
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

VALID_PAUSE_ON_EVENTS: frozenset[str] = frozenset(
    {
        "wave_start",
        "new_enemy_type",
        "leak_danger",
        "hero_died",
        "hero_ready",
        "hero_level_up",
        "life_lost",
        "tower_blocked",
        "tower_destroyed",
        "next_wave_ready",
        "path_activated",
        "build_complete",
    }
)

DEFAULT_PAUSE_ON_EVENTS: tuple[str, ...] = (
    "wave_start",
    "new_enemy_type",
    "leak_danger",
    "hero_died",
    "hero_ready",
    "life_lost",
    "tower_blocked",
    "tower_destroyed",
    "path_activated",
)

MAX_ACT_BATCH = 20
MAX_EXECUTE_SECONDS = 60.0

GAME_DIR_NAMES: dict[str, str] = {
    "kr1": "KR1",
    "kr2": "KR2 Frontiers",
    "kr3": "KR3 Origins",
}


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
        self._client = KRBridgeClient(host=host, port=port, timeout=timeout)

        self._base_data_dir: Path | None = Path(data_dir) if data_dir is not None else None
        self._active_game_id: str = "unknown"
        self.runs_dir, self.notes_dir, self.overlay_path = self._resolve_game_dirs(self._active_game_id)

        self._battle_key: tuple[Any, ...] | None = None
        self._recorder: BlackboxRecorder | None = None
        self._last_event_seq: int = 0
        self._outcome_finalized: bool = False
        self._last_attribution: dict[str, Any] | None = None
        self._pending_adjustments: list[str] = []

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
        self._client.close()

    def _call_bridge(self, fn_name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Invoke a KRBridgeClient method with a single transparent reconnect attempt on connection drop."""
        fn = getattr(self._client, fn_name)
        try:
            return fn(*args, **kwargs)
        except BridgeConnectionError:
            self._client.close()
            return fn(*args, **kwargs)

    def _extract_battle_key(self, state: dict[str, Any]) -> tuple[Any, ...] | None:
        battle = state.get("battle")
        if not isinstance(battle, dict):
            return None
        return (
            str(state.get("game") or "unknown"),
            battle.get("level_idx"),
            battle.get("level_mode"),
            battle.get("level_difficulty"),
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

    def _finalize_run(self, *, adjustments: list[str] | None = None) -> dict[str, Any] | None:
        if self._recorder is None:
            return None
        if self._outcome_finalized:
            return self._last_attribution

        merged_adj = list(self._pending_adjustments)
        if adjustments:
            merged_adj.extend(adjustments)
        self._pending_adjustments.clear()

        run_path = self._recorder.save()
        analysis = self._recorder.analyze()
        _, note_dirs, _ = self._resolve_game_dirs(self._recorder.game_id)
        _, note_path = update_note_from_analysis(
            analysis,
            adjustments=merged_adj or None,
            data_dir=note_dirs,
        )
        self._outcome_finalized = True
        self._last_attribution = {
            "outcome": analysis["outcome"],
            "stars": analysis["stars"],
            "lives_left": analysis["lives_left"],
            "total_lives_lost": analysis["total_lives_lost"],
            "root_causes": analysis["root_causes"],
            "leaks_by_wave": analysis["leaks_by_wave"],
            "leaks_by_path": analysis["leaks_by_path"],
            "resource_waste": analysis["resource_waste"],
            "run_file": str(run_path),
            "note_file": str(note_path),
        }
        return self._last_attribution

    def _sync_state_and_events(
        self,
        *,
        allow_wave_peek: bool = False,
        since_event_seq: int | None = None,
        advance_cursor: bool | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
        state = self._call_bridge("get_state", allow_wave_peek=allow_wave_peek)
        self._sync_game_dirs(state)
        key = self._extract_battle_key(state)
        state_event_seq = int(state.get("event_seq") or 0)

        # Detect fresh battle or in-game restart (event_seq reset backwards or battle key changed)
        if key is not None:
            if (
                self._recorder is None
                or self._battle_key != key
                or (state_event_seq < self._last_event_seq)
            ):
                self._reset_run_recorder(state)

        cursor = self._last_event_seq if since_event_seq is None else int(since_event_seq)
        ev_resp = self._call_bridge("get_events", since_seq=cursor, limit=200)
        new_events: list[dict[str, Any]] = list(ev_resp.get("events") or [])
        last_seq = max(int(ev_resp.get("last_seq") or 0), state_event_seq)
        should_advance = (since_event_seq is None) if advance_cursor is None else bool(advance_cursor)
        if should_advance:
            self._last_event_seq = max(self._last_event_seq, last_seq)

        attribution: dict[str, Any] | None = None
        if self._recorder is not None:
            self._recorder.record_state(state)
            self._recorder.record_events(new_events)
            battle = state.get("battle") or {}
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
        note = self._load_current_note(state)
        digest = summarize_state(state, topology=topo, stage_note=note)
        digest["event_seq"] = self._last_event_seq
        digest["new_events"] = new_events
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

        state, _, attribution = self._sync_state_and_events(allow_wave_peek=False)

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
            if holder_id is not None:
                hk = str(holder_id)
                found = next(
                    (t for t in towers if str(t.get("holder_id")) == hk or str(t.get("id")) == hk),
                    None,
                )
                if found is None:
                    raise BridgeCommandError("INVALID_TARGET", f"Tower/holder not found: {holder_id}")
                return {
                    "target": "tower",
                    "tower": found,
                    "topology": topo_map.get(str(found.get("holder_id"))),
                    "upgrade_analysis": analyze_tower_upgrade_ranges(
                        found,
                        paths,
                        gold=battle_gold,
                        sampled_paths=sampled_paths,
                    ),
                }
            return {
                "target": "tower",
                "towers": [
                    {
                        **t,
                        "topology": topo_map.get(str(t.get("holder_id"))),
                        "upgrade_analysis": analyze_tower_upgrade_ranges(
                            t,
                            paths,
                            gold=battle_gold,
                            sampled_paths=sampled_paths,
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
            note = self._load_current_note(state)
            if note is None:
                raise BridgeCommandError("NOT_IN_BATTLE", "Enter a stage to inspect its dimension-isolated notes")
            cur_loadout = (
                self._recorder.initial_loadout
                if (self._recorder is not None and self._recorder.initial_loadout is not None)
                else build_loadout_fingerprint(state)
            )
            out_notes: dict[str, Any] = {"target": "notes", "note": note}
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
            f"Unsupported inspect target={target!r}; choose from 'topology', 'tower', 'loadout', 'notes', 'blackbox', 'waves'",
        )

    # ------------------------------------------------------------------
    # Tool 3: act (Fail-Fast single or batch native write orders)
    # ------------------------------------------------------------------
    def _wait_after_restart(
        self,
        *,
        pre_tick: int | None = None,
        pre_wave: int | None = None,
        timeout_sec: float = 6.0,
    ) -> dict[str, Any]:
        start_wall = time.monotonic()
        deadline = start_wall + timeout_sec
        last_state: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            time.sleep(0.15)
            st = self._call_bridge("get_state", allow_wave_peek=False)
            last_state = st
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
            if restarted_ok:
                self._reset_run_recorder(st)
                return st
        if last_state is not None:
            self._reset_run_recorder(last_state)
            return last_state
        raise BridgeConnectionError("Timed out waiting for level to reload after restart_level")

    def _wait_after_dismiss_notification(self, *, timeout_sec: float = 1.5) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_sec
        last_state: dict[str, Any] = {}
        while time.monotonic() < deadline:
            time.sleep(0.05)
            st = self._call_bridge("get_state", allow_wave_peek=False)
            last_state = st
            if not st.get("notification_open"):
                return st
        return last_state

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
            if cmd not in ALLOWED_ACT_COMMANDS:
                raise BridgeCommandError(
                    "DISALLOWED_COMMAND",
                    f"Order #{idx} command {cmd!r} is not allowed in gameplay MCP",
                )

        if adjustments:
            self._pending_adjustments.extend(str(a) for a in adjustments if str(a).strip())

        results: list[dict[str, Any]] = []
        attribution_on_restart: dict[str, Any] | None = None

        for idx, order in enumerate(orders):
            cmd = str(order["cmd"])
            params = {k: v for k, v in order.items() if k != "cmd"}
            pre_tick: int | None = None
            pre_wave: int | None = None

            # If restarting mid-run after leaks/actions, persist blackbox & merge facts before wiping
            if cmd == "restart_level":
                if self._recorder is not None:
                    pre_tick = self._recorder.last_battle_meta.get("tick")
                    pre_wave = self._recorder.last_battle_meta.get("wave_group_number")
                    if not self._outcome_finalized and (
                        self._recorder.events or self._recorder.actions or self._pending_adjustments
                    ):
                        attribution_on_restart = self._finalize_run()

            try:
                resp = self._call_bridge("request", cmd, params if params else None)
            except BridgeCommandError as exc:
                if self._recorder is not None:
                    self._recorder.record_action(cmd, params, ok=False, error_code=exc.code)
                # Refresh current gold best-effort for caller context
                gold_now = None
                try:
                    st_err = self._call_bridge("get_state", allow_wave_peek=False)
                    gold_now = (st_err.get("battle") or {}).get("gold")
                except BridgeError:
                    pass
                return {
                    "ok": False,
                    "executed_count": len(results),
                    "total_orders": len(orders),
                    "failed_step": idx,
                    "failed_cmd": cmd,
                    "error": {"code": exc.code, "message": exc.message, "detail": exc.detail},
                    "gold": gold_now,
                    "results": results,
                }

            if self._recorder is not None:
                self._recorder.record_action(cmd, params, ok=True)
            results.append({"step": idx, "cmd": cmd, "data": resp})

            if cmd == "dismiss_notification" and resp.get("notification_open"):
                st_closed = self._wait_after_dismiss_notification()
                results[-1]["data"]["notification_open"] = bool(st_closed.get("notification_open"))
                results[-1]["data"]["paused"] = bool(st_closed.get("paused"))

            if cmd == "restart_level":
                st_fresh = self._wait_after_restart(pre_tick=pre_tick, pre_wave=pre_wave)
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
    def execute(
        self,
        *,
        max_seconds: float = 8.0,
        pause_on: list[str] | None = None,
        gold_trigger: int | None = None,
        hero_low_hp: float | None = None,
        leak_danger_nodes: float | None = None,
        leak_critical_nodes: float | None = None,
        leak_critical_eta: float | None = None,
        include_map: bool = False,
        watchdog_override: float | None = None,
    ) -> tuple[dict[str, Any], Path | None]:
        max_sec = float(max_seconds)
        if max_sec <= 0 or max_sec > MAX_EXECUTE_SECONDS:
            raise BridgeCommandError(
                "INVALID_PARAMS",
                f"max_seconds must be in (0, {MAX_EXECUTE_SECONDS}], got {max_sec}",
            )

        triggers = list(DEFAULT_PAUSE_ON_EVENTS) if pause_on is None else [str(x) for x in pause_on]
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
        if leak_danger_nodes is not None and leak_danger_nodes < 0:
            raise BridgeCommandError("INVALID_PARAMS", "leak_danger_nodes must be >= 0")
        if leak_critical_nodes is not None and leak_critical_nodes < 0:
            raise BridgeCommandError("INVALID_PARAMS", "leak_critical_nodes must be >= 0")
        if leak_critical_eta is not None and leak_critical_eta < 0:
            raise BridgeCommandError("INVALID_PARAMS", "leak_critical_eta must be >= 0")

        # Pre-flight battle gate check
        st_pre, _, attr_pre = self._sync_state_and_events(allow_wave_peek=False)
        if not st_pre.get("in_battle"):
            if (st_pre.get("battle") or {}).get("game_outcome") is not None:
                return self._build_observe_payload(
                    st_pre,
                    [],
                    attr_pre or self._last_attribution,
                    include_map=include_map,
                    extra={"stop_reason": "game_outcome"},
                )
            raise BridgeCommandError("NOT_IN_BATTLE", "Cannot execute() outside an active battle")
        if st_pre.get("pause_menu_open"):
            raise BridgeCommandError("PAUSE_MENU_OPEN", "Native ESC pause menu is open; close it before execute()")
        if st_pre.get("notification_open"):
            raise BridgeCommandError("NOTIFICATION_OPEN", "In-game notification/tutorial popup is open; dismiss it first")

        cursor_before = self._last_event_seq
        started_gui_hidden = bool(st_pre.get("gui_hidden"))
        tset = set(triggers)
        self._call_bridge(
            "configure_auto_pause",
            enabled=True,
            wave_start=("wave_start" in tset),
            new_enemy_type=("new_enemy_type" in tset),
            leak_danger=("leak_danger" in tset),
            hero_died=("hero_died" in tset),
            hero_ready=("hero_ready" in tset),
            hero_level_up=("hero_level_up" in tset),
            life_lost=("life_lost" in tset),
            tower_blocked=("tower_blocked" in tset),
            tower_destroyed=("tower_destroyed" in tset),
            next_wave_ready=("next_wave_ready" in tset),
            path_activated=("path_activated" in tset),
            build_complete=("build_complete" in tset),
            leak_danger_nodes=leak_danger_nodes,
            leak_critical_nodes=leak_critical_nodes,
            leak_critical_eta=float(leak_critical_eta) if leak_critical_eta is not None else 0.0,
            max_run_seconds=max_sec,
            gold_threshold=float(gold_trigger) if gold_trigger is not None else 0.0,
            hero_low_hp=float(hero_low_hp) if hero_low_hp is not None else 0.0,
            clear_last=True,
        )
        self._call_bridge("set_paused", False)

        # Wall-clock watchdog prevents infinite hang if game minimizes, freezes, or blocks
        watchdog_sec = (
            float(watchdog_override)
            if watchdog_override is not None
            else max(15.0, max_sec * 2.0 + 10.0)
        )
        start_wall = time.monotonic()
        deadline = start_wall + watchdog_sec
        stop_reason: str | None = None

        while time.monotonic() < deadline:
            time.sleep(self.poll_interval)
            st = self._call_bridge("get_state", allow_wave_peek=False)
            battle = st.get("battle") or {}

            if battle.get("game_outcome") is not None:
                stop_reason = "game_outcome"
                break
            if st.get("pause_menu_open"):
                raise BridgeCommandError(
                    "PAUSE_MENU_OPEN",
                    "Execution interrupted: native ESC pause menu opened during execute()",
                )
            if st.get("notification_open"):
                stop_reason = "notification_open"
                break
            if not st.get("in_battle"):
                stop_reason = "left_battle"
                break
            if started_gui_hidden and not st.get("gui_hidden"):
                try:
                    self._call_bridge("set_paused", True)
                except BridgeError:
                    pass
                stop_reason = "cutscene_ended"
                break
            if st.get("paused") is True:
                lap = st.get("last_auto_pause")
                stop_reason = str(lap.get("reason")) if isinstance(lap, dict) and lap.get("reason") else "paused"
                break

        if stop_reason is None:
            # Watchdog expired: force-pause best-effort and fail fast
            try:
                self._call_bridge("set_paused", True)
            except BridgeError:
                pass
            raise BridgeCommandError(
                "WATCHDOG_TIMEOUT",
                f"execute() exceeded wall-clock watchdog ({watchdog_sec:.1f}s) without auto-pause or outcome",
            )

        # Pull final settled state & ALL incremental events accrued during execute()
        st_final, new_events, attribution = self._sync_state_and_events(
            allow_wave_peek=False,
            since_event_seq=cursor_before,
            advance_cursor=True,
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
            },
        )
