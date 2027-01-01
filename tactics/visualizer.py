"""Minimal 2D tactical map overlay renderer (Pillow) for LLM visual inspection.

Produces a crisp, low-footprint PNG (longest side <= 1024px) directly from `get_state()` + topology:
paths + direction arrows + SPAWN/EXIT markers, numbered tower slots `T#`, built tower types + range
ellipses, barrack rally points, heroes, enemies (color-coded by armor/magic/flying), and 1s lead strike crosshair.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from tactics.common import HEAVY_ARMOR, tower_slot
from tactics.topology import DEFAULT_ELLIPSE_ASPECT, analyze_tower_topology, compute_enemy_clusters

TOWER_COLORS: dict[str, tuple[int, int, int]] = {
    "archer": (46, 204, 113),
    "barrack": (66, 135, 245),
    "mage": (175, 100, 245),
    "engineer": (245, 158, 52),
    "artillery": (245, 158, 52),
    "build_animation": (245, 224, 66),
}


def _visible_waypoints(path: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Use the same entrance for framing and spawn badges, including older states."""
    start = path.get("start_node")
    for wp in path.get("waypoints") or []:
        if start is not None and wp.get("ni") is not None and wp["ni"] < start:
            continue
        if wp.get("x") is not None and wp.get("y") is not None:
            yield wp


def _collect_world_bounds(state: dict[str, Any]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    paths = state.get("paths") or []
    for p in paths:
        for wp in _visible_waypoints(p):
            xs.append(float(wp["x"]))
            ys.append(float(wp["y"]))
    # Don't let incoming units on the hidden approach expand the frame again.
    framed = bool(xs) and any(p.get("start_node") is not None for p in paths)
    groups = ("towers", "heroes") if framed else ("towers", "heroes", "enemies")
    for group_key in groups:
        for item in state.get(group_key) or []:
            pos = item.get("pos")
            if isinstance(pos, dict) and pos.get("x") is not None and pos.get("y") is not None:
                xs.append(float(pos["x"]))
                ys.append(float(pos["y"]))
            rpos = item.get("rally_pos")
            if isinstance(rpos, dict) and rpos.get("x") is not None and rpos.get("y") is not None:
                xs.append(float(rpos["x"]))
                ys.append(float(rpos["y"]))

    if not xs or not ys:
        return (0.0, 1024.0, 0.0, 768.0)

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    pad_x = max(28.0, (max_x - min_x) * 0.025)
    pad_y = max(28.0, (max_y - min_y) * 0.045)
    return (min_x - pad_x, max_x + pad_x, min_y - pad_y, max_y + pad_y)


def _draw_arrow(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: tuple[int, int, int],
    size: float = 8.0,
) -> None:
    dx, dy = x1 - x0, y1 - y0
    dist = math.hypot(dx, dy)
    if dist < 1e-3:
        return
    ux, uy = dx / dist, dy / dist
    mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
    px, py = -uy, ux
    tip = (mx + ux * size * 0.6, my + uy * size * 0.6)
    left = (mx - ux * size * 0.5 + px * size * 0.45, my - uy * size * 0.5 + py * size * 0.45)
    right = (mx - ux * size * 0.5 - px * size * 0.45, my - uy * size * 0.5 - py * size * 0.45)
    draw.polygon([tip, left, right], fill=color)


def _cluster_markers(
    items: list[dict[str, Any]],
    *,
    radius_px: float = 22.0,
) -> list[dict[str, Any]]:
    """Group co-located screen-space markers (e.g. shared spawn/exit points) into merged pills."""
    clusters: list[dict[str, Any]] = []
    for item in items:
        ix, iy = float(item["x"]), float(item["y"])
        placed = False
        for cl in clusters:
            if math.hypot(ix - cl["x"], iy - cl["y"]) <= radius_px:
                cl["items"].append(item)
                n = len(cl["items"])
                cl["x"] = sum(float(m["x"]) for m in cl["items"]) / n
                cl["y"] = sum(float(m["y"]) for m in cl["items"]) / n
                placed = True
                break
        if not placed:
            clusters.append({"x": ix, "y": iy, "items": [item]})
    return clusters


def _draw_pill_label(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.ImageFont,
    *,
    fill: tuple[int, int, int, int],
    outline: tuple[int, int, int, int],
    text_fill: tuple[int, int, int],
    bounds: tuple[float, float, float, float],
    pad_x: int = 5,
    pad_y: int = 3,
    outline_width: int = 1,
    halo_outline: tuple[int, int, int, int] | None = None,
) -> tuple[float, float]:
    """Draw a dynamic-width rounded badge clamped inside `bounds=(min_x, min_y, max_x, max_y)`."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = max(8, bbox[2] - bbox[0])
    th = max(8, bbox[3] - bbox[1])
    half_w = tw * 0.5 + pad_x
    half_h = th * 0.5 + pad_y
    min_bx, min_by, max_bx, max_by = bounds
    x = max(min_bx + half_w, min(max_bx - half_w, cx))
    y = max(min_by + half_h, min(max_by - half_h, cy))
    box = [x - half_w, y - half_h, x + half_w, y + half_h]
    if halo_outline is not None:
        halo = [box[0] - 3, box[1] - 3, box[2] + 3, box[3] + 3]
        draw.rounded_rectangle(halo, radius=7, outline=halo_outline, width=2)
    draw.rounded_rectangle(box, radius=5, fill=fill, outline=outline, width=outline_width)
    draw.text((x - tw * 0.5 - bbox[0], y - th * 0.5 - bbox[1]), text, fill=text_fill, font=font)
    return (x, y)


def render_tactical_map(
    state: dict[str, Any],
    output_path: Path | str,
    *,
    topology: dict[str, Any] | None = None,
    clusters: list[dict[str, Any]] | None = None,
    max_side: int = 1024,
) -> dict[str, Any]:
    """Render a compact 2D tactical overlay PNG (max_side <= 1024px) and return metadata."""
    max_side = min(int(max_side), 1024)
    towers = state.get("towers") or []
    paths = state.get("paths") or []
    enemies = state.get("enemies") or []
    heroes = state.get("heroes") or []
    battle = state.get("battle") or {}

    topo = topology if topology is not None else analyze_tower_topology(towers, paths)
    strike_clusters = clusters if clusters is not None else compute_enemy_clusters(enemies, paths)
    topo_map = topo.get("towers") or {}

    min_x, max_x, min_y, max_y = _collect_world_bounds(state)
    world_w = max(max_x - min_x, 100.0)
    world_h = max(max_y - min_y, 100.0)

    hud_h = 34
    legend_h = 24
    usable_max_h = max_side - hud_h - legend_h
    scale = min(max_side / world_w, usable_max_h / world_h)
    map_w = max(320, min(max_side, int(round(world_w * scale))))
    map_h = max(200, min(usable_max_h, int(round(world_h * scale))))
    img_w = map_w
    img_h = hud_h + map_h + legend_h
    # Re-ensure scale fits inside map_w x map_h cleanly
    scale = min((map_w - 16) / world_w, (map_h - 16) / world_h)
    off_x = (map_w - world_w * scale) * 0.5
    off_y = hud_h + (map_h - world_h * scale) * 0.5

    def w2p(wx: float, wy: float) -> tuple[float, float]:
        # Kingdom Rush Love2D world uses Y-up (0 at bottom); flip vertically to match on-screen view.
        px = off_x + (wx - min_x) * scale
        py = off_y + (max_y - wy) * scale
        return (px, py)

    img = Image.new("RGB", (img_w, img_h), (18, 23, 33))
    draw = ImageDraw.Draw(img, "RGBA")
    font = ImageFont.load_default()

    # Subtle background grid
    for gx in range(0, img_w, 64):
        draw.line([(gx, hud_h), (gx, hud_h + map_h)], fill=(28, 35, 48, 255), width=1)
    for gy in range(hud_h, hud_h + map_h, 64):
        draw.line([(0, gy), (img_w, gy)], fill=(28, 35, 48, 255), width=1)

    # 1. Draw paths, direction arrows, merged SPAWN/EXIT badges, incoming-wave highlights, and mid-path P# tags
    raw_nw = battle.get("next_wave")
    next_wave_paths: set[int] = set()
    if isinstance(raw_nw, dict) and raw_nw.get("ready"):
        for pi in raw_nw.get("paths") or []:
            try:
                next_wave_paths.add(int(pi))
            except (TypeError, ValueError):
                pass

    map_bounds = (4.0, float(hud_h + 4), float(img_w - 4), float(hud_h + map_h - 4))
    spawn_points: list[dict[str, Any]] = []
    exit_points: list[dict[str, Any]] = []
    path_polylines: list[tuple[int, bool, list[tuple[float, float]]]] = []

    # Antialias the native centerlines and road edges, keeping text at 1:1.
    roads = img.resize((img_w * 2, img_h * 2), Image.Resampling.NEAREST)
    road_draw = ImageDraw.Draw(roads, "RGBA")
    road_width = max(10, min(44, round(40 * scale)))
    for p in paths:
        wps = p.get("waypoints") or []
        if len(wps) < 2:
            continue
        active = bool(p.get("active", True))
        pts = [w2p(float(wp["x"]), float(wp["y"])) for wp in wps if wp.get("x") is not None and wp.get("y") is not None]
        if len(pts) < 2:
            continue
        pi = int(p.get("path_index") or 0)
        is_incoming = pi in next_wave_paths
        road_color = (82, 92, 108, 255) if active else (45, 50, 60, 180)
        center_color = (245, 195, 75, 235) if is_incoming else ((120, 138, 165, 220) if active else (65, 70, 82, 160))
        doubled = [(round(x * 2), round(y * 2)) for x, y in pts]
        road_draw.line(doubled, fill=road_color, width=road_width * 2, joint="curve")
        road_draw.line(doubled, fill=center_color, width=6 if is_incoming else 4, joint="curve")

        # Anchor diagonal approaches at the visible entrance before clamping and merging.
        entry = next(_visible_waypoints(p), None)
        sx, sy = w2p(float(entry["x"]), float(entry["y"])) if entry else pts[0]
        sx = max(map_bounds[0], min(map_bounds[2], sx))
        sy = max(map_bounds[1], min(map_bounds[3], sy))
        spawn_points.append({"x": sx, "y": sy, "pi": pi, "active": active})
        if not p.get("next_path_index"):
            exit_points.append({"x": pts[-1][0], "y": pts[-1][1], "pi": pi, "active": active})
        path_polylines.append((pi, active, pts))

    img.paste(roads.resize(img.size, Image.Resampling.LANCZOS))
    for pi, active, pts in path_polylines:
        arrow_stride = max(1, len(pts) // 5)
        arrow_col = (255, 215, 95) if pi in next_wave_paths else (180, 200, 225)
        for i in range(0, len(pts) - 1, arrow_stride):
            _draw_arrow(draw, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], arrow_col)

    placed_badges: list[tuple[float, float]] = []
    spawn_labels: list[str] = []
    for cl in _cluster_markers(spawn_points, radius_px=22.0):
        pis = sorted({int(m["pi"]) for m in cl["items"]})
        any_active = any(bool(m["active"]) for m in cl["items"])
        any_incoming = any(pi in next_wave_paths for pi in pis)
        label = "/".join(f"S{pi}" for pi in pis)
        if any_incoming:
            label = f"!{label}"
            fill = (245, 166, 35, 245)
            outline = (255, 245, 180, 255)
            text_fill = (15, 18, 24)
            halo = (255, 215, 64, 240)
        elif any_active:
            fill = (39, 174, 96, 235)
            outline = (255, 255, 255, 220)
            text_fill = (255, 255, 255)
            halo = None
        else:
            fill = (70, 78, 92, 215)
            outline = (160, 170, 185, 200)
            text_fill = (210, 215, 225)
            halo = None
        bx, by = _draw_pill_label(
            draw,
            cl["x"],
            cl["y"],
            label,
            font,
            fill=fill,
            outline=outline,
            text_fill=text_fill,
            bounds=map_bounds,
            outline_width=2 if any_incoming else 1,
            halo_outline=halo,
        )
        placed_badges.append((bx, by))
        spawn_labels.append(label)

    for cl in _cluster_markers(exit_points, radius_px=22.0):
        bx, by = _draw_pill_label(
            draw,
            cl["x"],
            cl["y"],
            "EXIT",
            font,
            fill=(214, 48, 49, 235),
            outline=(255, 255, 255, 220),
            text_fill=(255, 255, 255),
            bounds=map_bounds,
        )
        placed_badges.append((bx, by))

    # Draw collision-avoiding mid-path lane badges (P1, P2, ...) for overlapping branches
    mid_path_labels: list[str] = []
    cand_fracs = (0.50, 0.35, 0.65, 0.25, 0.75, 0.42, 0.58)
    for pi, active, pts in path_polylines:
        seg_lens = [math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
        total_len = sum(seg_lens)
        if total_len <= 1e-3:
            continue

        def _point_at_frac(frac: float) -> tuple[float, float]:
            target = total_len * frac
            acc = 0.0
            for idx_s, sl in enumerate(seg_lens):
                if acc + sl >= target and sl > 1e-6:
                    t = (target - acc) / sl
                    return (
                        pts[idx_s][0] + (pts[idx_s + 1][0] - pts[idx_s][0]) * t,
                        pts[idx_s][1] + (pts[idx_s + 1][1] - pts[idx_s][1]) * t,
                    )
                acc += sl
            return pts[len(pts) // 2]

        best_pt = _point_at_frac(0.50)
        best_min_dist = -1.0
        for frac in cand_fracs:
            cand = _point_at_frac(frac)
            min_d = min((math.hypot(cand[0] - bx, cand[1] - by) for bx, by in placed_badges), default=1e9)
            if min_d > best_min_dist:
                best_min_dist = min_d
                best_pt = cand
            if min_d >= 28.0:
                break

        is_incoming = pi in next_wave_paths
        p_label = f"P{pi}"
        bx, by = _draw_pill_label(
            draw,
            best_pt[0],
            best_pt[1],
            p_label,
            font,
            fill=(40, 48, 66, 225) if active else (32, 36, 46, 185),
            outline=(255, 205, 70, 245) if is_incoming else ((155, 180, 215, 220) if active else (95, 105, 120, 180)),
            text_fill=(255, 225, 110) if is_incoming else ((220, 232, 248) if active else (150, 160, 175)),
            bounds=map_bounds,
            pad_x=4,
            pad_y=2,
        )
        placed_badges.append((bx, by))
        mid_path_labels.append(p_label)

    # 2. Draw tower attack range ellipses (faint translucent layer underneath markers)
    for t in towers:
        pos = t.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None:
            continue
        if t.get("is_holder"):
            continue
        rng = t.get("attack_range") or t.get("rally_range")
        if not rng:
            continue
        ro = t.get("range_offset") or {}
        cx, cy = w2p(float(pos["x"]) + float(ro.get("x") or 0.0), float(pos["y"]) + float(ro.get("y") or 0.0))
        rx = float(rng) * scale
        ry = float(rng) * DEFAULT_ELLIPSE_ASPECT * scale
        col = TOWER_COLORS.get(str(t.get("type")), (140, 170, 210))
        draw.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=(col[0], col[1], col[2], 24), outline=(col[0], col[1], col[2], 120), width=1)

    # 3. Draw tower holders, built towers, and barrack rally points
    for t in towers:
        pos = t.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None:
            continue
        px, py = w2p(float(pos["x"]), float(pos["y"]))
        hk = str(tower_slot(t))
        tm = topo_map.get(hk) or {}
        is_choke = bool(tm.get("is_choke_point"))
        label = f"T{hk}"

        if t.get("is_holder"):
            ring_col = (56, 217, 245, 240) if is_choke else (200, 175, 110, 220)
            draw.ellipse([px - 12, py - 12, px + 12, py + 12], fill=(32, 38, 52, 220), outline=ring_col, width=2)
            draw.text((px - 10, py - 5), label, fill=ring_col[:3], font=font)
        else:
            if t.get("can_rally") and isinstance(t.get("rally_pos"), dict):
                rpos = t["rally_pos"]
                if rpos.get("x") is not None and rpos.get("y") is not None:
                    rx, ry = w2p(float(rpos["x"]), float(rpos["y"]))
                    draw.line([(px, py), (rx, ry)], fill=(90, 165, 255, 190), width=2)
                    draw.polygon([(rx, ry - 7), (rx + 7, ry - 3), (rx, ry + 1)], fill=(90, 180, 255, 240))
                    draw.line([(rx, ry - 7), (rx, ry + 5)], fill=(255, 255, 255, 240), width=1)

            ttype = str(t.get("type") or "tower")
            col = TOWER_COLORS.get(ttype, (160, 180, 200))
            draw.rectangle([px - 13, py - 11, px + 13, py + 11], fill=(col[0], col[1], col[2], 235), outline=(255, 255, 255, 240), width=2)
            lvl = t.get("level")
            tag = f"{ttype[:1].upper()}{lvl}" if not t.get("constructing") else "BLD"
            draw.text((px - 10, py - 5), tag, fill=(10, 14, 20), font=font)
            draw.text((px - 10, py + 13), label, fill=(220, 230, 245), font=font)

    # 4. Draw enemies
    for e in enemies:
        pos = e.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None:
            continue
        ex, ey = w2p(float(pos["x"]), float(pos["y"]))
        if e.get("flying"):
            ecol = (72, 235, 245)
        elif float(e.get("armor") or 0.0) >= HEAVY_ARMOR:
            ecol = (210, 218, 226)
        elif float(e.get("magic_armor") or 0.0) >= HEAVY_ARMOR:
            ecol = (224, 110, 255)
        else:
            ecol = (255, 92, 92)
        r = 6 if int(e.get("lives_cost") or 1) >= 3 else 4
        draw.ellipse([ex - r, ey - r, ex + r, ey + r], fill=ecol, outline=(15, 18, 25), width=1)
        hp, hp_max = e.get("hp"), e.get("hp_max")
        if hp is not None and hp_max and float(hp_max) > 0:
            ratio = max(0.0, min(1.0, float(hp) / float(hp_max)))
            draw.line([(ex - 5, ey - r - 3), (ex + 5, ey - r - 3)], fill=(60, 20, 20), width=2)
            draw.line([(ex - 5, ey - r - 3), (ex - 5 + 10 * ratio, ey - r - 3)], fill=(80, 235, 110), width=2)

    # 5. Draw top 1s lead strike crosshair(s)
    for idx, cl in enumerate(strike_clusters[:2]):
        lp = cl.get("lead_pos") or {}
        if lp.get("x") is None or lp.get("y") is None:
            continue
        sx, sy = w2p(float(lp["x"]), float(lp["y"]))
        draw.ellipse([sx - 11, sy - 11, sx + 11, sy + 11], outline=(255, 215, 64, 240), width=2)
        draw.line([(sx - 15, sy), (sx + 15, sy)], fill=(255, 215, 64, 240), width=1)
        draw.line([(sx, sy - 15), (sx, sy + 15)], fill=(255, 215, 64, 240), width=1)
        draw.text((sx + 13, sy - 12), f"C{idx + 1}({cl['count']})", fill=(255, 225, 100), font=font)

    # 6. Draw heroes
    for h in heroes:
        pos = h.get("pos")
        if not isinstance(pos, dict) or pos.get("x") is None:
            continue
        hx, hy = w2p(float(pos["x"]), float(pos["y"]))
        dead = bool(h.get("dead"))
        hcol = (130, 130, 130) if dead else (255, 205, 56)
        draw.polygon([(hx, hy - 10), (hx + 10, hy), (hx, hy + 10), (hx - 10, hy)], fill=hcol, outline=(255, 255, 255), width=2)
        draw.text((hx - 3, hy - 5), "X" if dead else "H", fill=(15, 18, 25), font=font)

    # 7. HUD Header & Compact Legend Footer
    draw.rectangle([0, 0, img_w, hud_h], fill=(10, 13, 20, 255))
    status_tag = "PAUSED" if state.get("paused") else "LIVE"
    next_tag = ""
    if isinstance(raw_nw, dict) and raw_nw.get("ready") and next_wave_paths:
        pstr = ",".join(str(p) for p in sorted(next_wave_paths))
        nw_num = raw_nw.get("wave_number", "?")
        next_tag = f" | Next W{nw_num} P[{pstr}]"
    hud_text = (
        f"{str(state.get('game', 'kr')).upper()} L{battle.get('level_idx', '?')} | "
        f"Wave {battle.get('wave_group_number', 0)}/{battle.get('wave_group_total', 0)} | "
        f"Gold {battle.get('gold', 0)} | Lives {battle.get('lives', 0)} | "
        f"Enemies {len(enemies)} | {status_tag}{next_tag}"
    )
    draw.text((10, 10), hud_text, fill=(235, 242, 255), font=font)

    draw.rectangle([0, hud_h + map_h, img_w, img_h], fill=(10, 13, 20, 255))
    # Horizontal radius in world units, independent of the screen aspect ratio.
    units = 150 if 150 * scale <= img_w * 0.32 else 50
    x1, y = img_w - 12, img_h - legend_h // 2
    x0 = x1 - round(units * scale)
    ink = (213, 226, 240)
    draw.line((x0, y, x1, y), fill=ink, width=2)
    for x in (x0, x1):
        draw.line((x, y - 5, x, y + 5), fill=ink, width=2)
    draw.text((x0 - 8, y), f"{units}w", anchor="rm", fill=ink, font=font)
    legend = "Legend: !S#=NextWave P#=Path T#=Holder(Cyan=Choke) A/B/M/E=Tower H=Hero | Red=Mob Silver=Arm Mag=MRes Cyan=Fly"
    if draw.textlength(legend, font=font) > x0 - 60:
        legend = "!S=Next P=Path T=Slot H=Hero Cyan=Choke"
    draw.text((10, hud_h + map_h + 6), legend, fill=(170, 185, 205), font=font)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)
    return {
        "path": str(out_path),
        "width": img_w,
        "height": img_h,
        "scale": scale,
        "bytes": out_path.stat().st_size,
        "spawn_labels": spawn_labels,
        "mid_path_labels": mid_path_labels,
    }
