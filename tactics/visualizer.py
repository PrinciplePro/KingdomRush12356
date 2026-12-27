"""Minimal 2D tactical map overlay renderer (Pillow) for LLM visual inspection.

Produces a crisp, low-footprint PNG (longest side <= 1024px) directly from `get_state()` + topology:
paths + direction arrows + SPAWN/EXIT markers, numbered tower slots `T#`, built tower types + range
ellipses, barrack rally points, heroes, enemies (color-coded by armor/magic/flying), and 1s lead strike crosshair.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from tactics.topology import DEFAULT_ELLIPSE_ASPECT, analyze_tower_topology, compute_enemy_clusters

TOWER_COLORS: dict[str, tuple[int, int, int]] = {
    "archer": (46, 204, 113),
    "barrack": (66, 135, 245),
    "mage": (175, 100, 245),
    "engineer": (245, 158, 52),
    "artillery": (245, 158, 52),
    "build_animation": (245, 224, 66),
}


def _collect_world_bounds(state: dict[str, Any]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    for p in state.get("paths") or []:
        for wp in p.get("waypoints") or []:
            if wp.get("x") is not None and wp.get("y") is not None:
                xs.append(float(wp["x"]))
                ys.append(float(wp["y"]))
    for group_key in ("towers", "heroes", "enemies"):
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
    pad_x = max(70.0, (max_x - min_x) * 0.08)
    pad_y = max(70.0, (max_y - min_y) * 0.10)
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

    # 1. Draw paths, direction arrows, SPAWN, and EXIT badges
    for p in paths:
        wps = p.get("waypoints") or []
        if len(wps) < 2:
            continue
        active = p.get("active", True)
        pts = [w2p(float(wp["x"]), float(wp["y"])) for wp in wps if wp.get("x") is not None and wp.get("y") is not None]
        if len(pts) < 2:
            continue
        road_color = (72, 82, 98, 255) if active else (45, 50, 60, 180)
        center_color = (120, 138, 165, 220) if active else (65, 70, 82, 160)
        draw.line(pts, fill=road_color, width=max(10, int(round(18 * scale))), joint="curve")
        draw.line(pts, fill=center_color, width=2)

        arrow_stride = max(1, len(pts) // 5)
        for i in range(0, len(pts) - 1, arrow_stride):
            _draw_arrow(draw, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], (180, 200, 225))

        sx, sy = pts[0]
        ex, ey = pts[-1]
        pi = p.get("path_index", "?")
        draw.ellipse([sx - 9, sy - 9, sx + 9, sy + 9], fill=(39, 174, 96, 230), outline=(255, 255, 255, 220))
        draw.text((sx - 6, sy - 5), f"S{pi}", fill=(255, 255, 255), font=font)
        draw.rectangle([ex - 16, ey - 8, ex + 16, ey + 8], fill=(214, 48, 49, 235), outline=(255, 255, 255, 220))
        draw.text((ex - 12, ey - 5), "EXIT", fill=(255, 255, 255), font=font)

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
        hk = str(t.get("holder_id") if t.get("holder_id") is not None else t.get("id"))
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
        elif float(e.get("armor") or 0.0) >= 0.4:
            ecol = (210, 218, 226)
        elif float(e.get("magic_armor") or 0.0) >= 0.4:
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
    hud_text = (
        f"{str(state.get('game', 'kr')).upper()} L{battle.get('level_idx', '?')} | "
        f"Wave {battle.get('wave_group_number', 0)}/{battle.get('wave_group_total', 0)} | "
        f"Gold {battle.get('gold', 0)} | Lives {battle.get('lives', 0)} | "
        f"Enemies {len(enemies)} | {status_tag}"
    )
    draw.text((10, 10), hud_text, fill=(235, 242, 255), font=font)

    draw.rectangle([0, hud_h + map_h, img_w, img_h], fill=(10, 13, 20, 255))
    legend = "Legend: T#=Holder (Cyan=Choke) | A/B/M/E=Tower | H=Hero | Red=Mob Silver=Armor Mag=MRes Cyan=Fly | +=1s Lead"
    draw.text((10, hud_h + map_h + 6), legend, fill=(170, 185, 205), font=font)

    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG", optimize=True)
    return {
        "path": str(out_path),
        "width": img_w,
        "height": img_h,
        "bytes": out_path.stat().st_size,
    }
