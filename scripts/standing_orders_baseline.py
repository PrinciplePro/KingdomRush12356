"""Read the three fixed KR1 blackboxes offline. Run with -m scripts.standing_orders_baseline RUNS_DIR."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from tactics.executor import pause_conflict

SAMPLES = (
    "kr1_L10_m1_d3_20261231T020435Z.json",
    "kr1_L11_m1_d3_20270101T052220Z.json",
    "kr1_L12_m1_d3_20270101T063851Z.json",
)
PURCHASES = {"build_tower", "upgrade_tower", "buy_tower_power"}


def _matched_click(action: dict, blocks: list[dict]) -> bool:
    if action["cmd"] != "click_entity" or action["ok"] is not True:
        return False
    params = action["params"]
    return any(
        (block.get("block_info") or {}).get("clickable") is True
        and (
            params.get("holder_id") is not None and params["holder_id"] == block.get("holder_id")
            or params.get("entity_id") is not None and params["entity_id"] == block["block_info"].get("blocker_id")
        )
        for block in blocks
    )


def measure(run: dict[str, Any]) -> dict[str, Any]:
    """Classify observed commands in [stop.tick, next.tick), including their settlement ticks."""
    decisions = run["decisions"]
    if not decisions or decisions[-1]["pause_reason"] != "game_outcome":
        raise ValueError("Expected a complete run ending in game_outcome")
    blocks = defaultdict(list)
    for event in run["events"]:
        if event["type"] == "tower_blocked":
            blocks[event["tick"]].append(event["data"])
    reasons = Counter()
    stats = dict.fromkeys((
        "no_actions", "pure_purchase", "pure_unblock", "pure_unblock_actions", "timed_stops",
        "conflicts", "detected", "false_positives", "tower_conflicts", "tower_detected",
    ), 0)
    for stop, following in zip(decisions, decisions[1:]):
        tick, primary = stop["tick"], stop["pause_reason"]
        reasons[primary] += 1
        actions = [a for a in run["actions"] if tick <= a["tick"] < following["tick"]]
        if not actions:
            stats["no_actions"] += 1
        others = stop.get("other_pause_reasons") or []
        detected = pause_conflict(primary, others)
        if any(reason != primary for reason in others):
            stats["conflicts"] += 1
            stats["detected"] += int(detected)
            if "tower_blocked" in [primary, *others]:
                stats["tower_conflicts"] += 1
                stats["tower_detected"] += int(detected)
            continue
        stats["false_positives"] += int(detected)
        if primary == "gold_threshold" and actions and all(
            a["ok"] is True and a["cmd"] in PURCHASES for a in actions
        ):
            stats["pure_purchase"] += 1
        if primary == "tower_blocked":
            targets = blocks[tick]
            if any((b.get("block_info") or {}).get("clickable") is not True for b in targets):
                stats["timed_stops"] += 1
            elif actions and all(_matched_click(a, targets) for a in actions):
                stats["pure_unblock"] += 1
                stats["pure_unblock_actions"] += len(actions)
    return {
        "decisions": len(decisions), "stops": sum(reasons.values()), "actions": len(run["actions"]),
        "reasons": dict(sorted(reasons.items())), **stats,
        "candidates": stats["pure_purchase"] + stats["pure_unblock"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs_dir", type=Path)
    args = parser.parse_args()
    totals, reasons = Counter(), Counter()
    for name in SAMPLES:
        raw = (args.runs_dir / name).read_bytes()
        row = measure(json.loads(raw))
        print(json.dumps({"file": name, "sha256": hashlib.sha256(raw).hexdigest(), **row}))
        reasons.update(row.pop("reasons"))
        totals.update(row)
    print(json.dumps({"total": dict(totals), "reasons": dict(sorted(reasons.items()))}))


if __name__ == "__main__":
    main()
