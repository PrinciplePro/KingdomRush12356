"""Pure-geometry tower-path topology, choke points, rally candidates, and enemy lead-cluster analysis.

Game-agnostic across Kingdom Rush titles (operates strictly on normalized `get_state()` paths/towers/enemies).
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from typing import Any

from tactics.common import pick, tower_slot

DEFAULT_TOWER_RANGE = 160.0
DEFAULT_RALLY_RANGE = 140.0
DEFAULT_ELLIPSE_ASPECT = 0.7
ROAD_DEDUP_CELL_PX = 20.0
CHOKE_TOP_FRACTION = 0.30
JUNCTION_DIVERGE_DIST_PX = 45.0
JUNCTION_WINDOW_PX = 120.0

Cell = tuple[int, int]  # quantized road cell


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
            tail = float(p.get("remaining_after_path_px") or 0)
            if tail and sampled[pi]:
                for sp in sampled[pi]:
                    sp["to_exit"] += tail
                    sp["frac"] = sp["s"] / (sampled[pi][-1]["s"] + tail)
    return sampled


def _quantize_cell(x: float, y: float, cell_px: float = ROAD_DEDUP_CELL_PX) -> tuple[int, int]:
    return (int(round(x / cell_px)), int(round(y / cell_px)))


def _window_samples(
    samples: list[dict[str, float]],
    center_idx: int,
    window_px: float,
) -> list[tuple[float, float]]:
    center_s = samples[center_idx]["s"]
    lo = center_s - window_px
    hi = center_s + window_px
    return [(sp["x"], sp["y"]) for sp in samples if lo <= sp["s"] <= hi]


def _paths_diverge_near(
    pts_a: list[tuple[float, float]],
    pts_b: list[tuple[float, float]],
    diverge_px: float,
) -> bool:
    div_sq = diverge_px * diverge_px
    for ax, ay in pts_a:
        if all((ax - bx) ** 2 + (ay - by) ** 2 >= div_sq for bx, by in pts_b):
            return True
    for bx, by in pts_b:
        if all((bx - ax) ** 2 + (by - ay) ** 2 >= div_sq for ax, ay in pts_a):
            return True
    return False


def _find_geometric_junction_cells(
    sampled_paths: dict[int, list[dict[str, float]]],
    *,
    cell_px: float = ROAD_DEDUP_CELL_PX,
    window_px: float = JUNCTION_WINDOW_PX,
    diverge_px: float = JUNCTION_DIVERGE_DIST_PX,
) -> set[tuple[int, int]]:
    """Find quantized road cells where two distinct logical paths geometrically fork or merge."""
    cell_hits: dict[tuple[int, int], dict[int, list[int]]] = {}
    for pi, samples in sampled_paths.items():
        for idx, sp in enumerate(samples):
            cell = _quantize_cell(sp["x"], sp["y"], cell_px=cell_px)
            by_path = cell_hits.setdefault(cell, {})
            hits = by_path.setdefault(pi, [])
            if not hits or idx - hits[-1] >= 2:
                hits.append(idx)

    junction_cells: set[tuple[int, int]] = set()
    for cell, by_path in cell_hits.items():
        if len(by_path) < 2:
            continue
        pis = sorted(by_path.keys())
        is_junction = False
        for i in range(len(pis)):
            p1 = pis[i]
            s1 = sampled_paths[p1]
            # Use first representative hit for each path in this cell
            w1 = _window_samples(s1, by_path[p1][0], window_px)
            for j in range(i + 1, len(pis)):
                p2 = pis[j]
                s2 = sampled_paths[p2]
                w2 = _window_samples(s2, by_path[p2][0], window_px)
                if _paths_diverge_near(w1, w2, diverge_px):
                    is_junction = True
                    break
            if is_junction:
                break
        if is_junction:
            junction_cells.add(cell)
    return junction_cells


def _count_spatial_components(cells: set[tuple[int, int]], max_chebyshev_gap: int = 2) -> int:
    """Count disconnected physical road branches inside a tower's covered quantized cells."""
    if not cells:
        return 0
    remaining = set(cells)
    components = 0
    while remaining:
        start = next(iter(remaining))
        remaining.remove(start)
        components += 1
        queue = deque([start])
        while queue:
            gx, gy = queue.popleft()
            neighbors = [
                (nx, ny)
                for (nx, ny) in remaining
                if max(abs(nx - gx), abs(ny - gy)) <= max_chebyshev_gap
            ]
            for nb in neighbors:
                remaining.remove(nb)
                queue.append(nb)
    return components


def attack_ellipses(towers: list[dict[str, Any]], *, air_only: bool = False) -> list[tuple[str, float, float, float]]:
    # Actual attack ellipses only. A holder's planning radius and a barrack's
    # rally radius never contribute fire, even if they cover the same road.
    fire = []
    for tower in towers:
        if air_only and tower.get("can_hit_air") is not True:
            continue
        origin = tower.get("fire_origin")
        pos = origin or tower.get("pos") or {}
        radius = float((origin.get("range") if origin else tower.get("attack_range")) or 0)
        if (radius <= 0 or tower.get("manual_target") or tower.get("is_holder")
                or tower.get("blocked") or tower.get("constructing")
                or pos.get("x") is None or pos.get("y") is None):
            continue
        ro = {} if origin else tower.get("range_offset") or {}
        fire.append((f"T{tower_slot(tower)}", pos["x"] + (ro.get("x") or 0), pos["y"] + (ro.get("y") or 0), radius))
    return fire


def covering_towers(fire, x: float, y: float, aspect: float = DEFAULT_ELLIPSE_ASPECT) -> list[str]:
    return [slot for slot, cx, cy, radius in fire if _ellipse_dist(x, y, cx, cy, aspect) <= radius]


def _air_coverage(towers, paths, sampled, aspect):
    """Approximate main-road coverage by automatic basic attacks, not DPS or kill probability."""
    fire = attack_ellipses(towers, air_only=True)
    links = {p["path_index"]: p["next_path_index"] for p in paths if p.get("next_path_index")}
    segments = {}
    for pi, road in sampled.items():
        slots = set()
        last, gap, length = [], None, 0.0
        for point in road:
            hits = covering_towers(fire, point["x"], point["y"], aspect)
            if hits:
                slots.update(hits)
                length += point["seg_len"]
                last, gap = hits, point["to_exit"]
        segments[pi] = slots, last, gap, length
    coverage = {}
    for start in segments:
        pi, seen, slots = start, set(), set()
        last, gap, length = [], None, 0.0
        while pi in segments and pi not in seen:
            seen.add(pi)
            local, hits, distance, covered = segments[pi]
            slots.update(local)
            length += covered
            if hits:
                last, gap = hits, distance
            pi = links.get(pi)
        coverage[str(start)] = {
            "towers": sorted(slots), "covered_px": round(length, 1),
            "last_towers": last, "exit_gap_px": round(gap, 1) if gap is not None and pi is None else None,
        }
    return coverage


def _walk_covered_road(
    sampled_paths: dict[int, list[dict[str, float]]], cx: float, cy: float, radius: float, aspect: float,
) -> tuple[dict[int, float], dict[Cell, dict[int, float]], dict[Cell, tuple[float, float]], float | None]:
    """Road inside one ellipse: length per path, length per cell and path, weighted progress per cell, exit distance.

    Paths share road, so callers count each cell once by its longest path.
    """
    coverage_by_path: dict[int, float] = {}
    cell_path_len: dict[Cell, dict[int, float]] = {}
    cell_frac_sum: dict[Cell, tuple[float, float]] = {}
    min_dist_to_exit: float | None = None
    for pi, samples in sampled_paths.items():
        path_cov = 0.0
        for sp in samples:
            if _ellipse_dist(sp["x"], sp["y"], cx, cy, aspect=aspect) > radius:
                continue
            w = sp["seg_len"] if sp["seg_len"] > 0 else 6.0
            path_cov += w
            cell = _quantize_cell(sp["x"], sp["y"], cell_px=ROAD_DEDUP_CELL_PX)
            pl = cell_path_len.setdefault(cell, {})
            pl[pi] = pl.get(pi, 0.0) + w
            fsum, fw = cell_frac_sum.get(cell, (0.0, 0.0))
            cell_frac_sum[cell] = (fsum + sp["frac"] * w, fw + w)
            if min_dist_to_exit is None or sp["to_exit"] < min_dist_to_exit:
                min_dist_to_exit = sp["to_exit"]
        if path_cov > 0.0:
            coverage_by_path[pi] = round(path_cov, 1)
    return coverage_by_path, cell_path_len, cell_frac_sum, min_dist_to_exit


def analyze_tower_topology(
    towers: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    *,
    default_range: float = DEFAULT_TOWER_RANGE,
    default_rally_range: float = DEFAULT_RALLY_RANGE,
    aspect: float = DEFAULT_ELLIPSE_ASPECT,
    choke_length_threshold: float = 260.0,
    choke_top_fraction: float = CHOKE_TOP_FRACTION,
) -> dict[str, Any]:
    """Compute deduplicated road coverage, zone, exit distance, choke-point rank, and rally candidates per slot."""
    sampled_paths = _build_sampled_paths(paths)
    global_junction_cells = _find_geometric_junction_cells(sampled_paths)
    by_holder: dict[str, dict[str, Any]] = {}
    scored_on_path: list[tuple[str, float, float, int, int]] = []  # (key, score, unique_len, comps, juncs)
    fire = attack_ellipses(towers)

    def covering(x: float, y: float) -> list[str]:
        return covering_towers(fire, round(x, 1), round(y, 1), aspect)

    for t in towers:
        pos = t.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None or pos.get("y") is None:
            continue
        ro = t.get("range_offset") or {}
        cx = float(pos["x"]) + float(ro.get("x") or 0.0)
        cy = float(pos["y"]) + float(ro.get("y") or 0.0)

        # A manually aimed ray contributes no automatic road or rally coverage.
        manual = bool(t.get("manual_target"))
        atk_range = 0.0 if manual else float(t.get("attack_range") or t.get("rally_range") or default_range)
        ral_range = float(t.get("rally_range") or default_rally_range)
        safe_ral_range = ral_range * 0.88

        coverage_by_path, cell_path_len, cell_frac_sum, min_dist_to_exit = _walk_covered_road(
            {} if manual else sampled_paths, cx, cy, atk_range, aspect,
        )
        # Skip very first/last sample on path to avoid spawn/exit margin rejections
        rally_pool: list[tuple[float, float, float, int]] = [  # (to_exit, x, y, pi)
            (sp["to_exit"], sp["x"], sp["y"], pi)
            for pi, samples in sampled_paths.items()
            for sp in samples[1:-1]
            if not manual and _ellipse_dist(sp["x"], sp["y"], cx, cy, aspect=aspect) <= safe_ral_range
        ]

        covered_paths = sorted(coverage_by_path.keys())
        covered_cells = set(cell_path_len.keys())
        unique_len = 0.0
        weighted_frac_sum = 0.0
        for cell in covered_cells:
            phys_len = max(cell_path_len[cell].values())
            unique_len += phys_len
            fsum, fw = cell_frac_sum[cell]
            if fw > 0.0:
                weighted_frac_sum += (fsum / fw) * phys_len

        if unique_len <= 0.0:
            zone = "manual" if manual else "off_path"
            avg_frac = None
        else:
            avg_frac = weighted_frac_sum / unique_len
            if avg_frac < 0.35:
                zone = "front"
            elif avg_frac <= 0.70:
                zone = "mid"
            else:
                zone = "back"

        road_components = _count_spatial_components(covered_cells)
        junction_cells = len(covered_cells & global_junction_cells)
        choke_score = round(
            unique_len + max(0, road_components - 1) * 120.0 + min(120.0, junction_cells * 30.0),
            1,
        )

        # Rank the whole pool, not just its endpoints. Keep the exit fallback
        # even when a narrow coverage boundary lies within the spacing margin.
        rally_candidates: list[dict[str, Any]] = []
        if rally_pool:
            rally_pool.sort(key=lambda item: item[0])  # ascending dist to exit
            picks = [rally_pool[0], rally_pool[len(rally_pool) // 2], rally_pool[-1]]
            use_fire = bool(t.get("can_rally") and fire)
            if use_fire:
                ranked = sorted(rally_pool, key=lambda p: -len(covering(p[1], p[2])))
                if covering(ranked[0][1], ranked[0][2]):
                    picks = [ranked[0], rally_pool[0], *ranked[1:]]
            for to_exit, rx, ry, pi in picks:
                is_exit = (to_exit, rx, ry, pi) == rally_pool[0]
                spacing = 0.1 if use_fire and is_exit else 18.0
                if all(math.hypot(rx - c["x"], ry - c["y"]) >= spacing for c in rally_candidates):
                    candidate = {
                        "x": round(rx, 1), "y": round(ry, 1), "path_index": pi,
                        "dist_to_exit": round(to_exit, 1), "covered_by": covering(rx, ry),
                    }
                    if is_exit and t.get("can_rally"):
                        candidate["exit_fallback"] = True
                    rally_candidates.append(candidate)
                    if len(rally_candidates) == 3:
                        break

        holder_key = str(tower_slot(t))
        if unique_len > 0.0:
            scored_on_path.append((holder_key, choke_score, unique_len, road_components, junction_cells))

        by_holder[holder_key] = {
            "holder_id": t.get("holder_id"),
            **({"can_hit_air": t["can_hit_air"]} if "can_hit_air" in t else {}),
            "tower_id": t.get("id"),
            "effective_range": round(atk_range, 1),
            "covered_paths": covered_paths,
            "covered_length": round(unique_len, 1),
            "coverage_by_path": {str(k): v for k, v in coverage_by_path.items()},
            "road_components": road_components,
            "junction_cells": junction_cells,
            "choke_score": choke_score,
            "zone": zone,
            "avg_path_progress": round(avg_frac, 2) if avg_frac is not None else None,
            "min_dist_to_exit": round(min_dist_to_exit, 1) if min_dist_to_exit is not None else None,
            "is_choke_point": False,
            "rally_candidates": rally_candidates,
        }

    # Rank on-path holders by deduplicated choke_score and mark only standout Top-K chokes
    choke_holders: list[str] = []
    if scored_on_path:
        scored_on_path.sort(key=lambda item: (-item[1], item[0]))
        scores = [item[1] for item in scored_on_path]
        median_score = statistics.median(scores)
        min_score = min(scores)
        max_chokes = max(1, math.ceil(len(scored_on_path) * choke_top_fraction))
        for holder_key, score, unique_len, road_components, junction_cells in scored_on_path[:max_chokes]:
            if len(scored_on_path) >= 3:
                qualifies = (score >= median_score * 1.15) or (
                    (road_components >= 2 or junction_cells >= 1) and score >= median_score * 1.05
                )
            else:
                qualifies = (
                    (score > min_score)
                    or (road_components >= 2)
                    or (junction_cells >= 1)
                    or (unique_len >= choke_length_threshold)
                )
            if qualifies:
                by_holder[holder_key]["is_choke_point"] = True
                choke_holders.append(holder_key)

    return {
        "path_lengths": {
            str(pi): round(samples[-1]["s"], 1) if samples else 0.0 for pi, samples in sampled_paths.items()
        },
        "choke_holders": choke_holders,
        "air_coverage": _air_coverage(towers, paths, sampled_paths, aspect),
        "towers": by_holder,
    }


def compute_range_coverage(
    cx: float,
    cy: float,
    effective_range: float,
    sampled_paths: dict[int, list[dict[str, float]]],
    *,
    aspect: float = DEFAULT_ELLIPSE_ASPECT,
) -> dict[str, Any]:
    """Compute deduplicated road coverage for an ellipse centered at `(cx, cy)` with radius `effective_range`."""
    if effective_range <= 0.0 or not sampled_paths:
        return {
            "covered_paths": [],
            "covered_length": 0.0,
            "coverage_by_path": {},
            "min_dist_to_exit": None,
        }

    coverage_by_path, cell_path_len, _, min_dist_to_exit = _walk_covered_road(
        sampled_paths, cx, cy, effective_range, aspect,
    )
    unique_len = sum(max(pl.values()) for pl in cell_path_len.values())
    return {
        "covered_paths": sorted(coverage_by_path.keys()),
        "covered_length": round(unique_len, 1),
        "coverage_by_path": {str(k): v for k, v in coverage_by_path.items()},
        "min_dist_to_exit": round(min_dist_to_exit, 1) if min_dist_to_exit is not None else None,
    }


def analyze_tower_upgrade_ranges(
    tower: dict[str, Any],
    paths: list[dict[str, Any]],
    *,
    gold: float | None = None,
    aspect: float = DEFAULT_ELLIPSE_ASPECT,
    sampled_paths: dict[int, list[dict[str, float]]] | None = None,
    rallies: dict[str, dict] | None = None,
) -> dict[str, Any]:
    """Compute per-option affordability shortfall and multi-tier range coverage changes for `inspect(target='tower')`."""
    sp = sampled_paths if sampled_paths is not None else _build_sampled_paths(paths)
    own_slot = f"T{tower_slot(tower)}"

    def _coverage(source: dict[str, Any]) -> tuple[float, dict[str, Any]]:
        # A rally circle still describes accessible road, but never supplies fire.
        origin = source.get("fire_origin")
        pos = origin or tower.get("pos") or {}
        ro = {} if origin else source.get("range_offset", tower.get("range_offset")) or {}
        attack = origin.get("range") if origin else source.get("attack_range") or source.get("range")
        radius = float(attack or source.get("rally_range") or 0)
        if source.get("is_holder") or pos.get("x") is None or pos.get("y") is None or radius <= 0:
            return 0.0, {"covered_paths": [], "covered_length": 0.0}
        cx, cy = pos["x"] + (ro.get("x") or 0), pos["y"] + (ro.get("y") or 0)
        cov = compute_range_coverage(cx, cy, radius, sp, aspect=aspect)
        if (not attack or tower.get("manual_target") or source.get("manual_target")
                or source.get("blocked") or source.get("constructing")):
            return radius, cov
        # Native node hits and sampled road coverage can disagree at the ellipse edge.
        if source.get("partial_paths"):
            partial = [pi for pi in cov["covered_paths"] if pi in source["partial_paths"]]
            if partial:
                cov["partial_paths"] = partial
        if rallies:
            hits = [slot for slot, p in rallies.items() if slot != own_slot
                    and _ellipse_dist(p["x"], p["y"], cx, cy, aspect) <= radius]
            if hits:
                cov["rallies_covered"] = sorted(hits)
        return radius, cov

    cur_range, cur_cov = _coverage(tower)
    base_paths = set(cur_cov["covered_paths"])
    base_len = float(cur_cov["covered_length"])

    def _shortfall(price: Any, affordable: bool) -> int | None:
        if price is None:
            return None
        if affordable:
            return 0
        if gold is not None:
            return max(0, int(round(float(price) - float(gold))))
        return None

    def _analyze_options(opts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for o in opts:
            price = o.get("price")
            affordable = bool(o.get("affordable"))
            opt_range = o.get("range", o.get("attack_range"))
            opt_rally_range = o.get("rally_range")
            item: dict[str, Any] = {
                "template": o.get("template"),
                "target_template": o.get("target_template") or o.get("template"),
                "price": price,
                "affordable": affordable,
                "shortfall": _shortfall(price, affordable),
            }
            if opt_range is not None:
                item["range"] = opt_range
            if "can_hit_air" in o:
                item["can_hit_air"] = o["can_hit_air"]
            if opt_rally_range is not None:
                item["rally_range"] = opt_rally_range
            eff_r, cov = _coverage(o)
            if eff_r > 0.0:
                item.update(pick(cov, "covered_paths", "covered_length", "coverage_by_path",
                                 "partial_paths", "rallies_covered"))
                item["length_delta"] = round(cov["covered_length"] - base_len, 1)
                new_paths = [p for p in cov["covered_paths"] if p not in base_paths]
                if new_paths:
                    item["new_paths"] = new_paths
            out.append(item)
        return out

    analyzed_powers: list[dict[str, Any]] = []
    for p in tower.get("power_options") or []:
        price = p.get("price")
        maxed = bool(p.get("maxed"))
        affordable = bool(p.get("affordable"))
        analyzed_powers.append(
            {
                "power": p.get("power"),
                "level": p.get("level"),
                "max_level": p.get("max_level"),
                "maxed": maxed,
                "price": price,
                "affordable": affordable,
                "shortfall": 0 if maxed else _shortfall(price, affordable),
            }
        )

    return {
        "holder_id": tower.get("holder_id"),
        "tower_id": tower.get("id"),
        "current_range": round(cur_range, 1) if cur_range > 0.0 else None,
        "current_covered_paths": cur_cov["covered_paths"],
        "current_covered_length": cur_cov["covered_length"],
        **({"current_coverage_by_path": cur_cov["coverage_by_path"]} if cur_range else {}),
        **({"current_partial_paths": cur_cov["partial_paths"]} if "partial_paths" in cur_cov else {}),
        **pick(cur_cov, "rallies_covered"),
        "refund_gold": tower.get("refund_gold"),
        "build_options": _analyze_options(tower.get("build_options") or []),
        "upgrade_options": _analyze_options(tower.get("upgrade_options") or []),
        "power_options": analyzed_powers,
    }


def project_enemy_lead_pos(
    enemy: dict[str, Any],
    sampled_paths: dict[int, list[dict[str, float]]],
    lead_seconds: float = 1.0,
) -> tuple[float, float]:
    """Project an enemy forward by `effective_speed * lead_seconds` along its path polyline.

    Blocked or stunned enemies are projected with 0 lead (stay in place).
    Note: KR's `mod_slow` mutates `e.motion.max_speed` directly, so `effective_speed` (and `speed`)
    already reflect active slows — never multiply by `slow_factor` a second time.
    """
    pos = enemy.get("pos") or {}
    ex = float(pos.get("x") or 0.0)
    ey = float(pos.get("y") or 0.0)
    if enemy.get("blocked") or enemy.get("stunned"):
        return (ex, ey)
    raw_eff = enemy.get("effective_speed")
    speed = float(raw_eff) if raw_eff is not None else float(enemy.get("speed") or 0.0)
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
        eta = e.get("eta_sec")
        urgency = 1.6 if (ntg is not None and float(ntg) <= 20.0) else 1.0
        if eta is not None and eta <= 5:
            urgency = max(urgency, 1 + (5 - eta))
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

    # Keep one rescue option for a lone imminent leak even when four dense
    # high-HP groups would win every slot on total score alone.
    imminent = min((i for i, p in enumerate(projected)
                    if p["enemy"].get("eta_sec") is not None and p["enemy"]["eta_sec"] <= 5
                    and not (p["enemy"].get("blocked") or p["enemy"].get("stunned"))),
                   key=lambda i: projected[i]["enemy"]["eta_sec"], default=None)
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
            if len(clusters) == max_clusters - 1 and imminent is not None and imminent not in used and imminent not in members:
                continue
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
        rain = [e for e in member_enemies if e.get("rain_target")]
        rain_hint = {}
        if rain:
            target = min(rain, key=lambda e: ("lead_pos" not in e["rain_target"],
                                              e["eta_sec"] if e.get("eta_sec") is not None else math.inf))
            rain_hint["rain_target"] = {"enemy_id": target.get("id"), **target["rain_target"]}
        ntgs = [float(e["nodes_to_goal"]) for e in member_enemies if e.get("nodes_to_goal") is not None]
        clusters.append(
            {
                "count": len(member_enemies),
                "threat_score": round(best_score, 2),
                "total_hp": round(sum(float(e.get("hp") or 0.0) for e in member_enemies), 1),
                "lead_seconds": lead_seconds,
                "lead_pos": {"x": round(snap_x, 1), "y": round(snap_y, 1)},
                **rain_hint,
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
