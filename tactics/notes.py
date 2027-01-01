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


class NoteCorruptedError(ValueError):
    """The stage note cannot be used. The file is left exactly as found."""

    def __init__(self, path: Path, cause: Exception) -> None:
        self.path = path
        super().__init__(f"{path.name} was left untouched and needs repair ({type(cause).__name__}: {cause})")

    def as_error(self) -> dict[str, Any]:
        return {"code": "NOTE_CORRUPTED", "message": str(self), "path": str(self.path)}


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
        "schema_version": 2,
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
        "mechanics": {},
        "attempt_history": [],
    }


def _check_note(note: dict[str, Any], empty: dict[str, Any]) -> None:
    for field, default in empty.items():
        if not isinstance(note[field], type(default)):
            raise TypeError(f"{field} must be {type(default).__name__}")
    if note["key"] != empty["key"]:
        raise ValueError(f"key {note['key']} belongs to another stage")
    note_for_loadout(note, {})
    _leak_summary([leak for entry in note["attempt_history"] for leak in entry.get("leaks", [])])


def load_note(
    game_id: str,
    level_idx: int,
    level_mode: int,
    level_difficulty: int,
    *,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    path = note_path_for(game_id, level_idx, level_mode, level_difficulty, data_dir=data_dir)
    note = _empty_note(game_id, level_idx, level_mode, level_difficulty)
    if path.is_file():
        try:
            note = _parse_note(path.read_bytes(), note)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise NoteCorruptedError(path, exc) from exc
    return note


def _parse_note(data: bytes, empty: dict[str, Any]) -> dict[str, Any]:
    raw = json.loads(data.decode("utf-8"))
    if raw.get("schema_version", 1) == 1:
        # The old maxima could span many attempts. Even a known last_loadout
        # cannot tell us which attempt contributed each enemy, path or leak.
        for field in ("leak_facts", "observed_enemies", "observed_waves"):
            old = raw.pop(field, None)
            if old:
                raw.setdefault("legacy", {})[field] = old
        history = raw.get("attempt_history") or []
        raw["attempt_history"] = history[-MAX_HISTORY_ITEMS:]
        raw.setdefault("attempts_count", len(history))
        raw.setdefault("best_stars", max((item.get("stars", 0) for item in history), default=0))
        raw.pop("schema_version", None)
    note = {**empty, **raw}
    _check_note(note, empty)
    # Old v2 reports unioned temporary bans across every poll. Isolate only
    # those labels in the parsed copy. Reading a note never writes a migration.
    for name, info in note["observed_enemies"].items():
        if "immune_to" in info and info.get("immunity_verified") is not True:
            old = note.setdefault("legacy", {}).setdefault("unverified_immunities", {})
            old[name] = info.pop("immune_to")
    return note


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


def build_loadout_fingerprint(
    state_or_loadout: dict[str, Any], *, first_deployment: bool = False,
) -> dict[str, Any]:
    """Compute compact deterministic loadout fingerprint decoupled from in-stage XP/level drift.

    - `stage_reset` (KR1): hashes ONLY deployed hero template IDs (sorted) + effective star upgrades.
    - `persistent` (KR2/KR3): also includes opening level and allocated skill points.
      A mid-battle attachment is not evidence of an opening level.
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

    wave = (state_or_loadout.get("rules" if is_report else "battle") or {}).get("wave_group_number")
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
            initial_lv = h.get("initial_lv")
            if initial_lv is None and (wave in (None, 0) or first_deployment):
                initial_lv = (h.get("progression") or {}).get("lv") or h.get("lv") or h.get("level")
            heroes_norm.append(
                {
                    "template": tpl,
                    "initial_lv": int(initial_lv) if initial_lv is not None else None,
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
                old, new = ph.get("initial_lv"), ch.get("initial_lv")
                if old is not None and new is not None and old != new:
                    changes.append(f"initial_lv({ch.get('template')}): {old}->{new}")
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

        if not changes and current_loadout.get("mode") == "persistent" and any(
            h.get("initial_lv") is None for h in prev_heroes + cur_heroes if isinstance(h, dict)
        ):
            # Legacy or mid-run snapshot. A missing level alone proves no change.
            return None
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


def _merge_observed_stats(dst: dict[str, Any], src: dict[str, Any], fields: tuple[str, ...]) -> None:
    """Keep a scalar while all samples agree. Live extrema are not base stats."""
    for key in fields:
        bounds = (src.get("observed_ranges") or {}).get(key)
        if bounds is None and src.get(key) is None:
            continue
        lo, hi = bounds or (src[key], src[key])
        old = (dst.get("observed_ranges") or {}).get(key)
        if old or key in dst:
            left, right = old or (dst[key], dst[key])
            lo, hi = min(left, lo), max(right, hi)
        if lo == hi:
            dst[key] = lo
        else:
            dst.pop(key, None)
            dst.setdefault("observed_ranges", {})[key] = [lo, hi]


def merge_enemy_sighting(dst: dict[str, Any], src: dict[str, Any], wave: int) -> None:
    """Same observed-only semantics within a run and across runs."""
    dst["stats_basis"] = "observed"
    dst["first_seen_wave"] = min(dst.get("first_seen_wave", wave), wave)
    _merge_observed_stats(dst, src, ("hp_max", "armor", "magic_armor", "lives_cost"))
    if "flying" in src:
        dst["flying"] = bool(dst.get("flying") or src["flying"])
    # Only a complete native sample can replace this fact. In particular, an
    # empty verified sample clears it, while an old bridge or phase gap cannot.
    if src.get("immunity_verified") is True:
        dst["immunity_verified"] = True
        if src.get("immune_to"):
            dst["immune_to"] = sorted(set(src["immune_to"]))
        else:
            dst.pop("immune_to", None)
    for key in ("dodge", "death_spawn_count", "death_explosion"):
        if key in src:
            dst[key] = src[key]


def _leak_summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce raw events OR per-attempt summaries, preserving counts, ranges and unions."""
    index: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        key = (row["wave"], row.get("path_index"), row["template_name"])
        if key not in index:
            index[key] = {
                "wave": key[0], "path_index": key[1], "template_name": key[2],
                "occurrences": 0, "max_lives_cost": 0, "max_idle_gold": 0,
                "flying": False, "unused_abilities_seen": [],
            }
        fact = index[key]
        fact["occurrences"] += row.get("occurrences", 1)
        fact["max_lives_cost"] = max(fact["max_lives_cost"], row.get("max_lives_cost", row.get("lives_cost", 1)))
        fact["max_idle_gold"] = max(fact["max_idle_gold"], row.get("max_idle_gold", row.get("idle_gold", 0)))
        fact["flying"] |= bool(row.get("flying"))
        _merge_observed_stats(fact, row, ("armor", "magic_armor"))
        for ability in row.get("unused_abilities_seen", row.get("ready_air_abilities", row.get("ready_abilities"))) or []:
            if ability not in fact["unused_abilities_seen"]:
                fact["unused_abilities_seen"].append(ability)
    return sorted(index.values(), key=lambda x: (x["wave"], -x["occurrences"], x["template_name"]))


def note_for_loadout(note: dict[str, Any], loadout: dict[str, Any]) -> dict[str, Any]:
    """Project one config from the retained attempts. No second aggregate to go stale."""
    sig = loadout.get("sig")
    incomplete = loadout.get("mode") == "persistent" and any(
        h.get("initial_lv") is None for h in loadout.get("heroes", [])
    )
    current = []
    others = {}
    for entry in note.get("attempt_history") or []:
        previous = entry.get("loadout_sig")
        if sig and previous == sig and not incomplete:
            current.append(entry)
        else:
            summary = others.setdefault(previous or "unassigned", {"attempts": 0, "recorded_leaks": 0})
            summary["attempts"] += 1
            summary["recorded_leaks"] += sum(leak["occurrences"] for leak in entry.get("leaks", []))
            if "leaks" not in entry:
                summary["missing_summaries"] = summary.get("missing_summaries", 0) + 1
    view = {
        **note, "loadout_sig": sig, "attempt_history": current,
        "leak_facts": _leak_summary([leak for entry in current for leak in entry.get("leaks", [])]),
    }
    if others:
        view["other_loadouts"] = others
    if incomplete:
        view["initial_lv_unknown"] = True
    return view


def _merge_facts(note: dict[str, Any], analysis: dict[str, Any]) -> None:
    for name, info in (analysis.get("observed_enemies") or {}).items():
        merge_enemy_sighting(note["observed_enemies"].setdefault(name, {}), info, info.get("first_seen_wave", 0))

    waves = note["observed_waves"]
    for wave, sample in (analysis.get("observed_waves") or {}).items():
        if "by_path" not in sample:
            # A legacy report has no reliable path/species pairing.
            note.setdefault("legacy", {}).setdefault("observed_waves", {})[str(wave)] = sample
            continue
        previous = waves.get(str(wave), {})
        if sample.get("partial") and previous and not previous.get("partial"):
            continue
        waves[str(wave)] = sample
    note["observed_waves"] = dict(sorted(waves.items(), key=lambda pair: int(pair[0])))

    mechanics = note["mechanics"]
    for key, value in analysis.get("mechanics", {}).items():
        if key == "initial_locked_towers":
            mechanics[key] = value
        elif key == "special_towers":
            for slot, tower in value.items():
                mechanics.setdefault(key, {}).setdefault(slot, {}).update(tower)
        elif key == "interactables":
            for name, positions in value.items():
                seen = mechanics.setdefault(key, {}).setdefault(name, [])
                seen.extend(pos for pos in positions if pos not in seen)
        else:
            mechanics.setdefault(key, {}).update(value)


def update_note_from_analysis(
    analysis: dict[str, Any],
    *,
    adjustments: list[str] | None = None,
    data_dir: Path | str | None = None,
) -> tuple[dict[str, Any], Path]:
    """Store shared facts once and retain exactly one scoped record per attempt."""
    note = load_note(**analysis["key"], data_dir=data_dir)
    note["attempts_count"] += 1
    stars = int(analysis.get("stars") or 0)
    note["best_stars"] = max(note["best_stars"], stars)
    try:
        _merge_facts(note, analysis)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        # Hand-edited facts can parse and still be unusable. Nothing is saved.
        raise NoteCorruptedError(note_path_for(**analysis["key"], data_dir=data_dir), exc) from exc

    loadout = analysis.get("loadout") or {}
    if loadout.get("sig"):
        note["last_loadout"] = loadout
    entry = {
        "attempt_id": note["attempts_count"],
        "ts": analysis.get("started_at") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "loadout_sig": loadout.get("sig"),
        "outcome": analysis.get("outcome", "unknown"),
        "stars": stars,
        "lives_left": int(analysis.get("lives_left") or 0),
        "total_lives_lost": int(analysis.get("total_lives_lost") or 0),
        "root_causes": list(analysis.get("root_causes") or []),
        "leaks": _leak_summary(analysis.get("leak_events") or []),
        "adjustments": _sanitize_adjustments(adjustments),
    }
    for key in ("diagnostics", "formation"):
        if analysis.get(key):
            entry[key] = analysis[key]
    note["attempt_history"] = (note["attempt_history"] + [entry])[-MAX_HISTORY_ITEMS:]
    path = save_note(note, data_dir=data_dir)
    # The writer returns all retained attempts, plus a transient summary for
    # this loadout (only this attempt if its opening was unobserved).
    view = note_for_loadout(note, loadout)
    facts = view["leak_facts"] if view["attempt_history"] else entry["leaks"]
    return {**note, "loadout_sig": entry["loadout_sig"], "leak_facts": facts}, path


def append_adjustments(
    key: dict[str, Any], attempt_id: int, adjustments: list[str], *, data_dir: Path,
) -> bool:
    """A post-outcome restart can annotate only the exact already-counted attempt."""
    note = load_note(**key, data_dir=data_dir)
    for entry in note["attempt_history"]:
        if entry.get("attempt_id") == attempt_id:
            entry["adjustments"] = _sanitize_adjustments(entry["adjustments"] + adjustments)
            save_note(note, data_dir=data_dir)
            return True
    return False
