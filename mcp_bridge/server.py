"""Kingdom Rush 4-tool MCP Server (`observe`, `inspect`, `act`, `execute`) built on `mcp>=2.0` (`MCPServer`).

Strict Semantic Boundary:
- Exposes ONLY the 4 gameplay semantic tools: `observe`, `inspect`, `act`, `execute`.
- NEVER exposes arbitrary `run_lua`, shell execution, or raw memory/gold/HP mutation.

Usage:
    .venv\\Scripts\\python.exe -m mcp_bridge.server --data-dir "D:\\My Coding\\AI-GamePlay-Sandbox\\KingdomRushPlay"
"""

from __future__ import annotations

import argparse
import json
from functools import partial, wraps
from pathlib import Path
from typing import Any, Callable

import anyio
from mcp import types
from mcp.server.mcpserver import Image, MCPServer

from mcp_bridge.session import TacticalSession
from tactics.bridge_client import (
    DEFAULT_HOST, DEFAULT_PORT, BridgeCommandError, BridgeError, CallCancellation, current_call,
)
from tactics.executor import StandingOrders


def _ok_result(payload: dict[str, Any], image_path: Path | None = None) -> types.CallToolResult:
    content: list[types.TextContent | types.ImageContent] = [
        types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
    ]
    if image_path is not None and image_path.is_file():
        content.append(Image(path=image_path).to_image_content())
    return types.CallToolResult(content=content, is_error=False)


def _err_result(code: str, message: str, detail: Any = None) -> types.CallToolResult:
    err: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
        err["detail"] = detail
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps({"ok": False, "error": err}, ensure_ascii=False))],
        is_error=True,
    )


def _cancellable(tool: Callable[..., types.CallToolResult]) -> Callable:
    """Keep the public signature. AnyIO copies this request's context into the worker."""
    @wraps(tool)
    async def invoke(*args: Any, **kwargs: Any) -> types.CallToolResult:
        cancelled = anyio.get_cancelled_exc_class()

        def scope_cancelled() -> bool:
            # Check from the worker even if the dispatcher has cancelled the
            # scope but this async task has not yet had a turn to signal it.
            try:
                anyio.from_thread.check_cancelled()
            except cancelled:
                return True
            return False

        cancel = CallCancellation(scope_cancelled)
        token = current_call.set(cancel)
        try:
            # The SDK normally shields synchronous tools until they finish.
            # Let this task receive cancellation while the worker owns cleanup.
            return await anyio.to_thread.run_sync(partial(tool, *args, **kwargs), abandon_on_cancel=True)
        except cancelled:
            cancel.cancel()
            raise
        finally:
            current_call.reset(token)

    return invoke


def create_server(
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_dir: Path | str | None = None,
    session: TacticalSession | None = None,
) -> tuple[MCPServer, TacticalSession]:
    """Build and wire the 4-tool Kingdom Rush MCPServer instance."""
    sess = session or TacticalSession(host=host, port=port, data_dir=data_dir)
    mcp = MCPServer(
        name="kingdom-rush-tactics",
        instructions=(
            "Tactical companion for Kingdom Rush (KR1 / KR2 Frontiers / KR3 Origins). "
            "Use observe() to inspect battlefield digest (set include_map=True for 2D overlay), "
            "inspect() for tower cards, topology, this run's seen enemies, stage notes and blackbox attribution, "
            "act(orders) for fail-fast native gameplay actions while paused, and "
            "execute(max_seconds, pause_on, gold_trigger) to advance time until the next tactical event."
        ),
    )

    @mcp.tool(
        name="observe",
        description=(
            "Read a compact tactical digest of the current battle (lane pressure, skull-flag next_wave preview "
            "with seen/unseen mask, top threats by control and ETA, 1s lead strike clusters, choke slots, "
            "tower block_info/special_actions/refund_gold/soldiers/affordable & shortfall hints, heroes with "
            "lv/xp_pct/state/idle_sec/near_tower/revive_sec/skills/clones, xp_stalled_sec after 12 combat seconds, "
            "rally covered_by tower IDs, exit_fallback, special_holder (inspect tower for costs), "
            "abilities, tactical interactables, special mode caps/locked_towers/hero_enabled, "
            "gui_hidden, notification_open, and incremental events). "
            "Air coverage is automatic basic tower geometry. exit_gap_px is the uncovered tail. "
            "aa_window_sec estimates time until the last covered node. For rain use rain_target.lead_pos "
            "when present (terrain checked, estimated first hit, random spread). "
            "Consider position_hint.order only at existing stops. idle_xp suggests a covered attack position. "
            "ranged_pressure suggests pulling back after a hit in an active shooter's range. Source unconfirmed. "
            "Protect the lane first and reassess at the next normal stop. "
            "Set include_map=True to also return a native 2D tactical overlay image (<=1024px) saved per game_id."
        ),
    )
    @_cancellable
    def observe(
        include_map: bool = False,
        since_event_seq: int | None = None,
    ) -> types.CallToolResult:
        try:
            payload, img_path = sess.observe(include_map=include_map, since_event_seq=since_event_seq)
            return _ok_result(payload, image_path=img_path)
        except BridgeCommandError as exc:
            return _err_result(exc.code, exc.message, exc.detail)
        except BridgeError as exc:
            return _err_result("BRIDGE_ERROR", str(exc))

    @mcp.tool(
        name="inspect",
        description=(
            "Deep read-only inspection without bloating observe(). "
            "target: 'topology' (full holder coverage, choke points, rally candidates, lead clusters), "
            "'tower' (special_holder costs, units, damage types, power prices, first_full_cooldown, shortfalls, coverage. "
            "partial_paths and current_partial_paths flag routes where the centerline is in range but enemies on at least "
            "one parallel track can bypass this tower's fire entirely. "
            "Use stats over localized descriptions for numbers. Arrays follow skill rank. A false first_full_cooldown "
            "does not bypass targeting, charge or proc conditions), "
            "'enemies' (only enemies seen on the board this run, first wave, immunities and dodge scope), "
            "'loadout' (opening static dossier: challenge rules/mode/lives_max/tower families, effective & raw star upgrades with cap diffs, self-describing hero cards with combat_profile/progression/localized skills & effective params, and ability upgrade levels), "
            "'notes' (dimension-isolated hard facts & observed_waves for this stage, plus loadout_changed alert when hero/skills/upgrades changed), "
            "'blackbox' (current run attribution & leak tower snapshots), or 'waves' (requires allow_wave_peek=True)."
        ),
    )
    @_cancellable
    def inspect(
        target: str = "topology",
        holder_id: str | None = None,
        allow_wave_peek: bool = False,
    ) -> types.CallToolResult:
        try:
            payload = sess.inspect(
                target=target,
                holder_id=holder_id,
                allow_wave_peek=allow_wave_peek,
            )
            return _ok_result(payload)
        except BridgeCommandError as exc:
            return _err_result(exc.code, exc.message, exc.detail)
        except BridgeError as exc:
            return _err_result("BRIDGE_ERROR", str(exc))

    @mcp.tool(
        name="act",
        description=(
            "Slot 3 only. Execute 1 or more native gameplay write orders sequentially (Fail-Fast on first error). "
            "If a purchase returns settled=false it is pending. Observe settlement before reordering. "
            "Allowed cmds: build_tower, upgrade_tower, buy_tower_power, sell_tower, set_rally_point, "
            "move_hero (x,y or near_tower='T#', optional hero_id including clones, offset='front' toward spawn, "
            "'center' default or 'back' toward exit, optional path_index for front/back), "
            "cast_ability, click_entity (entity_id or holder_id/tower_id unblock shortcut, clicks=1..10), "
            "buy_tower_soldier, buy_tower_attack, point_tower, send_next_wave, dismiss_notification, "
            "restart_level, set_paused. "
            "Optional adjustments: short factual notes to attach to stage notes on restart."
        ),
    )
    @_cancellable
    def act(
        orders: list[dict[str, Any]],
        adjustments: list[str] | None = None,
    ) -> types.CallToolResult:
        try:
            payload = sess.act(orders=orders, adjustments=adjustments)
            if payload.get("ok") is False:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                    is_error=True,
                )
            return _ok_result(payload)
        except BridgeCommandError as exc:
            return _err_result(exc.code, exc.message, exc.detail)
        except BridgeError as exc:
            return _err_result("BRIDGE_ERROR", str(exc))

    @mcp.tool(
        name="execute",
        description=(
            "Slot 3 only. Configure auto-pause triggers (pause_on supports wave_start, new_enemy_type, leak_danger, hero_died, "
            "hero_ready, hero_level_up, life_lost, tower_blocked, tower_destroyed, next_wave_ready, path_activated, "
            "build_complete). All default on except hero_level_up and build_complete. Explicit pause_on replaces defaults. "
            "next_wave_ready stops once per skull flag after wave 1 starts. Check the preview and call early if safe "
            "and clear, or let threats thin out. Avoid short polling for flags or position_hint. leak_danger "
            "warns at leak_danger_nodes / leak_danger_eta and escalates at leak_critical_nodes / leak_critical_eta "
            "(nodes OR estimated seconds). Nodes default to 30/10 per battle and persist within it. "
            "ETA defaults to 5/2 s per execute. For fliers warning also uses aa_window_sec until last tower coverage. "
            "Critical uses exit ETA. Zero disables that timer, leak_critical_eta=0 alone disables both. "
            "Unpause battle to advance up to max_seconds of simulation time, and block until a trigger, battle outcome, "
            "cutscene end, or popup occurs. Returns the fresh observe digest, incremental events, stop_reason, and attribution."
        ),
    )
    @_cancellable
    def execute(
        max_seconds: float = 8.0,
        pause_on: list[str] | None = None,
        gold_trigger: int | None = None,
        hero_low_hp: float | None = None,
        leak_danger_nodes: float | None = None,
        leak_critical_nodes: float | None = None,
        leak_danger_eta: float | None = None,
        leak_critical_eta: float | None = None,
        include_map: bool = False,
        standing_orders: StandingOrders | None = None,
    ) -> types.CallToolResult:
        try:
            payload, img_path = sess.execute(
                max_seconds=max_seconds,
                pause_on=pause_on,
                gold_trigger=gold_trigger,
                hero_low_hp=hero_low_hp,
                leak_danger_nodes=leak_danger_nodes,
                leak_critical_nodes=leak_critical_nodes,
                leak_danger_eta=leak_danger_eta,
                leak_critical_eta=leak_critical_eta,
                include_map=include_map,
                standing_orders=standing_orders,
            )
            return _ok_result(payload, image_path=img_path)
        except BridgeCommandError as exc:
            return _err_result(exc.code, exc.message, exc.detail)
        except BridgeError as exc:
            return _err_result("BRIDGE_ERROR", str(exc))

    return mcp, sess


def main() -> int:
    parser = argparse.ArgumentParser(description="Kingdom Rush 4-tool MCP Server (stdio).")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Sandbox directory for runs/, notes/, and latest_overlay.png",
    )
    args = parser.parse_args()

    mcp, sess = create_server(host=args.host, port=args.port, data_dir=args.data_dir)
    try:
        mcp.run(transport="stdio")
    finally:
        sess.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
