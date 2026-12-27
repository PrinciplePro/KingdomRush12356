"""Dimension-isolated, hard-fact per-level notes store for iterative human-style retry evolution.

Isolated strictly by `(game_id, level_idx, level_mode, level_difficulty)` into a configurable
`data_dir` (default: `<repo>/notes/`, gitignored). Stores only objective facts (no verbose prose).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_NOTES_DIR = Path(__file__).resolve().parent.parent / "notes"
MAX_HISTORY_ITEMS = 20
MAX_ADJUSTMENTS_PER_ATTEMPT = 8
MAX_ADJUSTMENT_CHARS = 80


def note_path_for(
    game_id: str,
    level_idx: int,
    level_mode: int,
    level_difficulty: int,
    *,
    data_dir: Path | str | None = None,
) -> Path:
    root = Path(data_dir) if data_dir is not None else DEFAULT_NOTES_DIR
    return root / f"{game_id}_L{int(level_idx):02d}_m{int(level_mode)}_d{int(level_difficulty)}.json"


def _empty_note(game_id: str, level_idx: int, level_mode: int, level_difficulty: int) -> dict[str, Any]:
    return {
        "key": {
            "game_id": str(game_id),
            "level_idx": int(level_idx),
            "level_mode": int(level_mode),
            "level_difficulty": int(level_difficulty),
        },
        "attempts_count": 0,
        "best_stars": 0,
        "observed_enemies": {},
        "observed_waves": {},
        "leak_facts": [],
        "attempt_history": [],
    }


def load_note(
    game_id: str,
    level_idx: int,
    level_mode: int,
    level_difficulty: int,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    path = note_path_for(game_id, level_idx, level_mode, level_difficulty, data_dir=data_dir)
    if not path.is_file():
        return _empty_note(game_id, level_idx, level_mode, level_difficulty)
    return json.loads(path.read_text(encoding="utf-8"))


def save_note(note: dict[str, Any], *, data_dir: Path | str | None = None) -> Path:
    key = note["key"]
    path = note_path_for(
        key["game_id"],
        key["level_idx"],
        key["level_mode"],
        key["level_difficulty"],
        data_dir=data_dir,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(note, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def _sanitize_adjustments(adjustments: list[str] | None) -> list[str]:
    if not adjustments:
        return []
    out: list[str] = []
    for item in adjustments[:MAX_ADJUSTMENTS_PER_ATTEMPT]:
        s = " ".join(str(item).split()).strip()
        if s:
            out.append(s[:MAX_ADJUSTMENT_CHARS])
    return out


def update_note_from_analysis(
    analysis: dict[str, Any],
    *,
    adjustments: list[str] | None = None,
    data_dir: Path | str | None = None,
) -> tuple[dict[str, Any], Path]:
    """Merge objective post-battle attribution facts into the dimension-isolated stage note."""
    key = analysis["key"]
    note = load_note(
        key["game_id"],
        key["level_idx"],
        key["level_mode"],
        key["level_difficulty"],
        data_dir=data_dir,
    )

    note["attempts_count"] = int(note.get("attempts_count", 0)) + 1
    stars = int(analysis.get("stars") or 0)
    note["best_stars"] = max(int(note.get("best_stars", 0)), stars)

    # Merge observed enemies (hard stats only)
    obs = note.setdefault("observed_enemies", {})
    for tname, info in (analysis.get("observed_enemies") or {}).items():
        prev = obs.get(tname)
        if prev is None:
            obs[tname] = {
                "hp_max": info.get("hp_max"),
                "armor": float(info.get("armor") or 0.0),
                "magic_armor": float(info.get("magic_armor") or 0.0),
                "flying": bool(info.get("flying")),
                "lives_cost": int(info.get("lives_cost") or 1),
                "first_seen_wave": int(info.get("first_seen_wave") or 0),
            }
        else:
            if info.get("hp_max") and (prev.get("hp_max") is None or info["hp_max"] > prev["hp_max"]):
                prev["hp_max"] = info["hp_max"]
            prev["armor"] = max(float(prev.get("armor") or 0.0), float(info.get("armor") or 0.0))
            prev["magic_armor"] = max(float(prev.get("magic_armor") or 0.0), float(info.get("magic_armor") or 0.0))
            prev["flying"] = bool(prev.get("flying")) or bool(info.get("flying"))
            prev["lives_cost"] = max(int(prev.get("lives_cost") or 1), int(info.get("lives_cost") or 1))
            if info.get("first_seen_wave") is not None:
                prev["first_seen_wave"] = min(
                    int(prev.get("first_seen_wave") or info["first_seen_wave"]),
                    int(info["first_seen_wave"]),
                )

    # Merge per-wave observed path & enemy composition rhythm (strictly from live observation)
    obs_waves = note.setdefault("observed_waves", {})
    for wk, winfo in (analysis.get("observed_waves") or {}).items():
        if not isinstance(winfo, dict):
            continue
        wk_str = str(wk)
        prev_w = obs_waves.get(wk_str)
        if prev_w is None:
            prev_w = {"paths": [], "enemies": {}}
            obs_waves[wk_str] = prev_w
        merged_paths = set(int(p) for p in (prev_w.get("paths") or []))
        merged_paths.update(int(p) for p in (winfo.get("paths") or []))
        prev_w["paths"] = sorted(merged_paths)
        prev_enemies = prev_w.setdefault("enemies", {})
        for tname, cnt in (winfo.get("enemies") or {}).items():
            prev_enemies[str(tname)] = max(int(prev_enemies.get(str(tname)) or 0), int(cnt or 0))
    note["observed_waves"] = dict(
        sorted(obs_waves.items(), key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])))
    )

    # Merge hard leak facts indexed by (wave, path_index, template_name)
    leak_index: dict[tuple[int, Any, str], dict[str, Any]] = {}
    for lf in note.get("leak_facts") or []:
        leak_index[(int(lf["wave"]), lf.get("path_index"), str(lf["template_name"]))] = lf

    for ev in analysis.get("leak_events") or []:
        lk = (int(ev["wave"]), ev.get("path_index"), str(ev["template_name"]))
        existing = leak_index.get(lk)
        if existing is None:
            existing = {
                "wave": lk[0],
                "path_index": lk[1],
                "template_name": lk[2],
                "occurrences": 0,
                "max_lives_cost": int(ev.get("lives_cost") or 1),
                "armor": float(ev.get("armor") or 0.0),
                "magic_armor": float(ev.get("magic_armor") or 0.0),
                "flying": bool(ev.get("flying")),
                "max_idle_gold": int(ev.get("idle_gold") or 0),
                "unused_abilities_seen": [],
            }
            leak_index[lk] = existing

        existing["occurrences"] += 1
        existing["max_lives_cost"] = max(existing["max_lives_cost"], int(ev.get("lives_cost") or 1))
        existing["armor"] = max(existing["armor"], float(ev.get("armor") or 0.0))
        existing["magic_armor"] = max(existing["magic_armor"], float(ev.get("magic_armor") or 0.0))
        existing["flying"] = existing["flying"] or bool(ev.get("flying"))
        existing["max_idle_gold"] = max(existing["max_idle_gold"], int(ev.get("idle_gold") or 0))
        for ab in ev.get("ready_abilities") or []:
            if ab not in existing["unused_abilities_seen"]:
                existing["unused_abilities_seen"].append(ab)

    note["leak_facts"] = sorted(
        leak_index.values(),
        key=lambda x: (x["wave"], -x["occurrences"], x["template_name"]),
    )

    # Append compact attempt history (bounded, factual)
    hist = note.setdefault("attempt_history", [])
    hist.append(
        {
            "ts": analysis.get("started_at") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
            "outcome": analysis.get("outcome", "unknown"),
            "stars": stars,
            "lives_left": int(analysis.get("lives_left") or 0),
            "total_lives_lost": int(analysis.get("total_lives_lost") or 0),
            "root_causes": list(analysis.get("root_causes") or []),
            "adjustments": _sanitize_adjustments(adjustments),
        }
    )
    if len(hist) > MAX_HISTORY_ITEMS:
        note["attempt_history"] = hist[-MAX_HISTORY_ITEMS:]

    saved_path = save_note(note, data_dir=data_dir)
    return note, saved_path
