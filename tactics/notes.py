"""Dimension-isolated, hard-fact per-level notes store for iterative human-style retry evolution.

Isolated strictly by `(game_id, level_idx, level_mode, level_difficulty)` into a configurable
`data_dir` (default: `<repo>/notes/`, gitignored). Stores only objective facts (no verbose prose).
"""

from __future__ import annotations

import hashlib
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


def build_loadout_fingerprint(state_or_loadout: dict[str, Any]) -> dict[str, Any]:
    """Compute compact deterministic loadout fingerprint decoupled from in-stage XP/level drift.

    - `stage_reset` (KR1): hashes ONLY deployed hero template IDs (sorted) + effective star upgrades.
    - `persistent` (KR2/KR3): hashes deployed hero template IDs + initial allocated skill points + effective star upgrades.
    """
    if not isinstance(state_or_loadout, dict):
        state_or_loadout = {}

    # Accept either raw bridge `get_state()` or `build_loadout_report()` dicts
    is_report = "rules" in state_or_loadout and "upgrades" in state_or_loadout
    if is_report:
        game_id = str((state_or_loadout.get("rules") or {}).get("game") or "").lower()
        raw_upg = (state_or_loadout.get("upgrades") or {}).get("effective") or {}
        raw_heroes = state_or_loadout.get("heroes") or []
    else:
        game_id = str(state_or_loadout.get("game") or "").lower()
        battle = state_or_loadout.get("battle") or {}
        upg_tbl = battle.get("upgrades") if isinstance(battle.get("upgrades"), dict) else {}
        raw_upg = upg_tbl.get("effective") or {}
        raw_heroes = state_or_loadout.get("heroes") or []

    # Determine progression mode from hero progression metadata (data-driven), fallback to game_id
    prog_mode: str | None = None
    non_clone_heroes: list[dict[str, Any]] = []
    for h in raw_heroes:
        if not isinstance(h, dict) or h.get("is_clone"):
            continue
        non_clone_heroes.append(h)
        prog = h.get("progression")
        if prog_mode is None and isinstance(prog, dict) and isinstance(prog.get("mode"), str):
            prog_mode = prog["mode"]
    if prog_mode is None:
        prog_mode = "stage_reset" if game_id == "kr1" else "persistent"

    upgrades_norm: dict[str, int] = {
        str(k): int(v)
        for k, v in sorted(raw_upg.items(), key=lambda kv: str(kv[0]))
        if v is not None
    }

    heroes_norm: list[dict[str, Any]] = []
    for h in non_clone_heroes:
        tpl = str(h.get("template_name") or h.get("template") or "")
        if not tpl:
            continue
        if prog_mode == "stage_reset":
            # Refinement #1: KR1 heroes reset to Lv1 each stage; omit transient in-stage lv & auto skills.
            heroes_norm.append({"template": tpl})
        else:
            skills_map: dict[str, int] = {}
            for sk in h.get("skills") or []:
                if not isinstance(sk, dict):
                    continue
                sk_id = str(sk.get("name") or sk.get("id") or "")
                if not sk_id:
                    continue
                sk_lv = int(sk.get("level") if sk.get("level") is not None else (sk.get("lv") or 0))
                skills_map[sk_id] = sk_lv
            heroes_norm.append(
                {
                    "template": tpl,
                    "skills": dict(sorted(skills_map.items())),
                }
            )
    heroes_norm.sort(key=lambda item: (item["template"], json.dumps(item, sort_keys=True)))

    canonical = {
        "mode": prog_mode,
        "heroes": heroes_norm,
        "upgrades": upgrades_norm,
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    sig = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    return {
        "sig": sig,
        "mode": prog_mode,
        "heroes": heroes_norm,
        "upgrades": upgrades_norm,
    }


def diff_loadout_against_note(
    note: dict[str, Any],
    current_loadout: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Compare current stage loadout fingerprint against the note's last recorded attempt.

    Backward compatible: legacy note files without `last_loadout` / `loadout_sig` return `None`.
    """
    if not isinstance(note, dict) or not isinstance(current_loadout, dict):
        return None
    cur_sig = current_loadout.get("sig")
    if not isinstance(cur_sig, str) or not cur_sig:
        return None

    prev_loadout = note.get("last_loadout") if isinstance(note.get("last_loadout"), dict) else None
    prev_sig = prev_loadout.get("sig") if prev_loadout else None
    if not isinstance(prev_sig, str) or not prev_sig:
        # Check attempt_history fallback for any recorded loadout_sig
        for item in reversed(note.get("attempt_history") or []):
            if isinstance(item, dict) and isinstance(item.get("loadout_sig"), str) and item["loadout_sig"]:
                prev_sig = item["loadout_sig"]
                break
    if not isinstance(prev_sig, str) or not prev_sig:
        # Legacy note without any loadout fingerprint -> stay silent & 100% compatible
        return None
    if prev_sig == cur_sig:
        return None

    changes: list[str] = []
    if prev_loadout is not None:
        prev_heroes = prev_loadout.get("heroes") or []
        cur_heroes = current_loadout.get("heroes") or []
        prev_tpls = [str(h.get("template")) for h in prev_heroes if isinstance(h, dict) and h.get("template")]
        cur_tpls = [str(h.get("template")) for h in cur_heroes if isinstance(h, dict) and h.get("template")]
        if prev_tpls != cur_tpls:
            p_str = ",".join(prev_tpls) or "none"
            c_str = ",".join(cur_tpls) or "none"
            changes.append(f"hero: {p_str} -> {c_str}")
        else:
            for ph, ch in zip(prev_heroes, cur_heroes):
                if not isinstance(ph, dict) or not isinstance(ch, dict):
                    continue
                ps = ph.get("skills") or {}
                cs = ch.get("skills") or {}
                if ps != cs:
                    sk_diffs = []
                    for sk_id in sorted(set(ps.keys()) | set(cs.keys())):
                        ov, nv = ps.get(sk_id, 0), cs.get(sk_id, 0)
                        if ov != nv:
                            sk_diffs.append(f"{sk_id}:{ov}->{nv}")
                    if sk_diffs:
                        changes.append(f"skills({ch.get('template')}): " + ", ".join(sk_diffs))

        prev_upgs = prev_loadout.get("upgrades") or {}
        cur_upgs = current_loadout.get("upgrades") or {}
        if prev_upgs != cur_upgs:
            u_diffs = []
            for k in sorted(set(prev_upgs.keys()) | set(cur_upgs.keys())):
                ov, nv = prev_upgs.get(k), cur_upgs.get(k)
                if ov != nv:
                    u_diffs.append(f"{k}:{ov}->{nv}")
            if u_diffs:
                changes.append("upgrades: " + ", ".join(u_diffs))

    if not changes:
        changes.append(f"loadout_sig: {prev_sig} -> {cur_sig}")

    return {
        "previous_sig": prev_sig,
        "current_sig": cur_sig,
        "changes": changes,
        "warning": (
            "Loadout changed since last attempt; reuse ONLY objective wave/enemy/mechanic facts "
            "and do NOT copy previous hero positioning."
        ),
    }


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
    loadout_fp = analysis.get("loadout") if isinstance(analysis.get("loadout"), dict) else None
    loadout_sig = loadout_fp.get("sig") if loadout_fp and isinstance(loadout_fp.get("sig"), str) else None
    if loadout_fp is not None and loadout_sig:
        note["last_loadout"] = loadout_fp

    hist = note.setdefault("attempt_history", [])
    hist_entry: dict[str, Any] = {
        "ts": analysis.get("started_at") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "outcome": analysis.get("outcome", "unknown"),
        "stars": stars,
        "lives_left": int(analysis.get("lives_left") or 0),
        "total_lives_lost": int(analysis.get("total_lives_lost") or 0),
        "root_causes": list(analysis.get("root_causes") or []),
        "adjustments": _sanitize_adjustments(adjustments),
    }
    if loadout_sig:
        hist_entry["loadout_sig"] = loadout_sig
    hist.append(hist_entry)
    if len(hist) > MAX_HISTORY_ITEMS:
        note["attempt_history"] = hist[-MAX_HISTORY_ITEMS:]

    saved_path = save_note(note, data_dir=data_dir)
    return note, saved_path
