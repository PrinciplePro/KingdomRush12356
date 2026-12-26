"""Pure-geometry tower-path topology, choke points, rally candidates, and enemy lead-cluster analysis.

Game-agnostic across Kingdom Rush titles (operates strictly on normalized `get_state()` paths/towers/enemies).
"""

from __future__ import annotations

import math
from typing import Any

DEFAULT_TOWER_RANGE = 160.0
DEFAULT_RALLY_RANGE = 140.0
DEFAULT_ELLIPSE_ASPECT = 0.7


def _ellipse_dist(x: float, y: float, cx: float, cy: float, aspect: float = DEFAULT_ELLIPSE_ASPECT) -> float:
    dx = x - cx
    dy = (y - cy) / aspect
    return math.hypot(dx, dy)


def _sample_polyline(waypoints: list[dict[str, Any]], step_px: float = 12.0) -> list[dict[str, float]]:
    """Densify a path polyline into evenly spaced samples with cumulative distance from start & exit."""
    pts: list[tuple[float, float]] = []
    for wp in waypoints:
        if "x" in wp and "y" in wp and wp["x"] is not None and wp["y"] is not None:
            pts.append((float(wp["x"]), float(wp["y"])))
    if not pts:
        return []
    if len(pts) == 1:
        return [{"x": pts[0][0], "y": pts[0][1], "s": 0.0, "to_exit": 0.0, "frac": 1.0, "seg_len": 0.0}]

    samples: list[dict[str, float]] = [{"x": pts[0][0], "y": pts[0][1], "s": 0.0, "seg_len": 0.0}]
    cum_s = 0.0
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        seg = math.hypot(x1 - x0, y1 - y0)
        if seg <= 1e-6:
            continue
        n_steps = max(1, int(math.ceil(seg / step_px)))
        sub_len = seg / n_steps
        for k in range(1, n_steps + 1):
            t = k / n_steps
            cum_s += sub_len
            samples.append({"x": x0 + (x1 - x0) * t, "y": y0 + (y1 - y0) * t, "s": cum_s, "seg_len": sub_len})

    total_len = max(cum_s, 1e-6)
    for sp in samples:
        sp["to_exit"] = max(0.0, cum_s - sp["s"])
        sp["frac"] = sp["s"] / total_len
    return samples


def _build_sampled_paths(paths: list[dict[str, Any]], step_px: float = 12.0) -> dict[int, list[dict[str, float]]]:
    sampled: dict[int, list[dict[str, float]]] = {}
    for p in paths:
        if not p.get("active", True):
            continue
        pi = int(p.get("path_index", 0))
        wps = p.get("waypoints") or []
        if pi > 0 and wps:
            sampled[pi] = _sample_polyline(wps, step_px=step_px)
    return sampled


def analyze_tower_topology(
    towers: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    *,
    default_range: float = DEFAULT_TOWER_RANGE,
    default_rally_range: float = DEFAULT_RALLY_RANGE,
    aspect: float = DEFAULT_ELLIPSE_ASPECT,
    choke_length_threshold: float = 260.0,
) -> dict[str, Any]:
    """Compute road coverage, zone, exit distance, choke-point status, and legal rally candidates per tower slot."""
    sampled_paths = _build_sampled_paths(paths)
    by_holder: dict[str, dict[str, Any]] = {}
    choke_holders: list[str] = []

    for t in towers:
        pos = t.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None or pos.get("y") is None:
            continue
        ro = t.get("range_offset") or {}
        cx = float(pos["x"]) + float(ro.get("x") or 0.0)
        cy = float(pos["y"]) + float(ro.get("y") or 0.0)

        atk_range = float(t.get("attack_range") or t.get("rally_range") or default_range)
        ral_range = float(t.get("rally_range") or default_rally_range)
        safe_ral_range = ral_range * 0.88

        coverage_by_path: dict[int, float] = {}
        weighted_frac_sum = 0.0
        total_len = 0.0
        min_dist_to_exit: float | None = None
        rally_pool: list[tuple[float, float, float, int]] = []  # (to_exit, x, y, pi)

        for pi, samples in sampled_paths.items():
            path_cov = 0.0
            for idx, sp in enumerate(samples):
                sx, sy = sp["x"], sp["y"]
                ed = _ellipse_dist(sx, sy, cx, cy, aspect=aspect)
                if ed <= atk_range:
                    w = sp["seg_len"] if sp["seg_len"] > 0 else 6.0
                    path_cov += w
                    weighted_frac_sum += sp["frac"] * w
                    total_len += w
                    if min_dist_to_exit is None or sp["to_exit"] < min_dist_to_exit:
                        min_dist_to_exit = sp["to_exit"]
                # Skip very first/last sample on path to avoid spawn/exit margin rejections
                if 0 < idx < len(samples) - 1 and ed <= safe_ral_range:
                    rally_pool.append((sp["to_exit"], sx, sy, pi))
            if path_cov > 0.0:
                coverage_by_path[pi] = round(path_cov, 1)

        covered_paths = sorted(coverage_by_path.keys())
        if total_len <= 0.0:
            zone = "off_path"
            avg_frac = None
        else:
            avg_frac = weighted_frac_sum / total_len
            if avg_frac < 0.35:
                zone = "front"
            elif avg_frac <= 0.70:
                zone = "mid"
            else:
                zone = "back"

        is_choke = (len(covered_paths) >= 2) or (total_len >= choke_length_threshold)

        # Pick up to 3 well-spaced rally candidates (prioritize closest-to-exit choke, mid, front)
        rally_candidates: list[dict[str, Any]] = []
        if rally_pool:
            rally_pool.sort(key=lambda item: item[0])  # ascending dist to exit
            picks = [rally_pool[0], rally_pool[len(rally_pool) // 2], rally_pool[-1]]
            for to_exit, rx, ry, pi in picks:
                if all(math.hypot(rx - c["x"], ry - c["y"]) >= 18.0 for c in rally_candidates):
                    rally_candidates.append(
                        {
                            "x": round(rx, 1),
                            "y": round(ry, 1),
                            "path_index": pi,
                            "dist_to_exit": round(to_exit, 1),
                        }
                    )

        holder_key = str(t.get("holder_id") if t.get("holder_id") is not None else t.get("id"))
        if is_choke:
            choke_holders.append(holder_key)

        by_holder[holder_key] = {
            "holder_id": t.get("holder_id"),
            "tower_id": t.get("id"),
            "effective_range": round(atk_range, 1),
            "covered_paths": covered_paths,
            "covered_length": round(total_len, 1),
            "coverage_by_path": {str(k): v for k, v in coverage_by_path.items()},
            "zone": zone,
            "avg_path_progress": round(avg_frac, 2) if avg_frac is not None else None,
            "min_dist_to_exit": round(min_dist_to_exit, 1) if min_dist_to_exit is not None else None,
            "is_choke_point": is_choke,
            "rally_candidates": rally_candidates,
        }

    return {
        "path_lengths": {
            str(pi): round(samples[-1]["s"], 1) if samples else 0.0 for pi, samples in sampled_paths.items()
        },
        "choke_holders": choke_holders,
        "towers": by_holder,
    }


def project_enemy_lead_pos(
    enemy: dict[str, Any],
    sampled_paths: dict[int, list[dict[str, float]]],
    lead_seconds: float = 1.0,
) -> tuple[float, float]:
    """Project an enemy forward by `speed * lead_seconds` along its path polyline."""
    pos = enemy.get("pos") or {}
    ex = float(pos.get("x") or 0.0)
    ey = float(pos.get("y") or 0.0)
    speed = float(enemy.get("speed") or 0.0)
    pi = enemy.get("path_index")
    if speed <= 0.0 or lead_seconds <= 0.0 or pi is None or int(pi) not in sampled_paths:
        return (ex, ey)

    samples = sampled_paths[int(pi)]
    if len(samples) < 2:
        return (ex, ey)

    # Locate closest sample along the path
    best_idx = 0
    best_d2 = float("inf")
    for idx, sp in enumerate(samples):
        d2 = (sp["x"] - ex) ** 2 + (sp["y"] - ey) ** 2
        if d2 < best_d2:
            best_d2 = d2
            best_idx = idx

    target_s = samples[best_idx]["s"] + speed * lead_seconds
    for idx in range(best_idx, len(samples)):
        if samples[idx]["s"] >= target_s:
            return (samples[idx]["x"], samples[idx]["y"])
    return (samples[-1]["x"], samples[-1]["y"])


def _snap_to_nearest_path(
    x: float, y: float, sampled_paths: dict[int, list[dict[str, float]]], max_snap_dist: float = 30.0
) -> tuple[float, float]:
    best_pt = (x, y)
    best_d = max_snap_dist
    for samples in sampled_paths.values():
        for sp in samples[1:-1] if len(samples) > 2 else samples:
            d = math.hypot(sp["x"] - x, sp["y"] - y)
            if d < best_d:
                best_d = d
                best_pt = (sp["x"], sp["y"])
    return best_pt


def compute_enemy_clusters(
    enemies: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    *,
    lead_seconds: float = 1.0,
    cluster_radius: float = 75.0,
    max_clusters: int = 4,
) -> list[dict[str, Any]]:
    """Identify high-density enemy clusters and recommended ~1s lead strike coordinates for abilities."""
    if not enemies:
        return []

    sampled_paths = _build_sampled_paths(paths)
    projected: list[dict[str, Any]] = []
    for e in enemies:
        pos = e.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None or pos.get("y") is None:
            continue
        lx, ly = project_enemy_lead_pos(e, sampled_paths, lead_seconds=lead_seconds)
        hp = float(e.get("hp") or 1.0)
        lives_cost = float(e.get("lives_cost") or 1.0)
        ntg = e.get("nodes_to_goal")
        urgency = 1.6 if (ntg is not None and float(ntg) <= 20.0) else 1.0
        weight = lives_cost * (1.0 + hp / 250.0) * urgency
        projected.append(
            {
                "enemy": e,
                "x": float(pos["x"]),
                "y": float(pos["y"]),
                "lx": lx,
                "ly": ly,
                "weight": weight,
            }
        )

    if not projected:
        return []

    # Greedy radius clustering around highest-density weighted seeds
    used: set[int] = set()
    clusters: list[dict[str, Any]] = []
    while len(used) < len(projected) and len(clusters) < max_clusters:
        best_seed = -1
        best_score = -1.0
        best_members: list[int] = []
        for i, item in enumerate(projected):
            if i in used:
                continue
            members = [
                j
                for j, other in enumerate(projected)
                if j not in used and math.hypot(other["lx"] - item["lx"], other["ly"] - item["ly"]) <= cluster_radius
            ]
            score = sum(projected[j]["weight"] for j in members)
            if score > best_score:
                best_score = score
                best_seed = i
                best_members = members
        if best_seed == -1 or not best_members:
            break

        for idx in best_members:
            used.add(idx)

        total_w = sum(projected[j]["weight"] for j in best_members)
        lead_x = sum(projected[j]["lx"] * projected[j]["weight"] for j in best_members) / total_w
        lead_y = sum(projected[j]["ly"] * projected[j]["weight"] for j in best_members) / total_w
        cur_x = sum(projected[j]["x"] for j in best_members) / len(best_members)
        cur_y = sum(projected[j]["y"] for j in best_members) / len(best_members)
        snap_x, snap_y = _snap_to_nearest_path(lead_x, lead_y, sampled_paths)

        member_enemies = [projected[j]["enemy"] for j in best_members]
        ntgs = [float(e["nodes_to_goal"]) for e in member_enemies if e.get("nodes_to_goal") is not None]
        clusters.append(
            {
                "count": len(member_enemies),
                "threat_score": round(best_score, 2),
                "total_hp": round(sum(float(e.get("hp") or 0.0) for e in member_enemies), 1),
                "lead_seconds": lead_seconds,
                "lead_pos": {"x": round(snap_x, 1), "y": round(snap_y, 1)},
                "current_center": {"x": round(cur_x, 1), "y": round(cur_y, 1)},
                "path_indexes": sorted({int(e["path_index"]) for e in member_enemies if e.get("path_index") is not None}),
                "enemy_ids": [e.get("id") for e in member_enemies],
                "has_flying": any(bool(e.get("flying")) for e in member_enemies),
                "max_armor": round(max((float(e.get("armor") or 0.0) for e in member_enemies), default=0.0), 2),
                "max_magic_armor": round(
                    max((float(e.get("magic_armor") or 0.0) for e in member_enemies), default=0.0), 2
                ),
                "min_nodes_to_goal": min(ntgs) if ntgs else None,
            }
        )

    clusters.sort(key=lambda c: (-c["threat_score"], c["min_nodes_to_goal"] if c["min_nodes_to_goal"] is not None else 1e9))
    return clusters
