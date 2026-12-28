"""Reviewed JSON snapshots in tests/snapshots.

A mismatch fails. To accept an intended change, set KR_SNAPSHOT_OUT to a directory under the system
temporary directory, run the tests, review the files written there and copy them over by hand. Tests
never update a snapshot themselves.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import unittest
from pathlib import Path
from typing import Any

SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "snapshots"
MAX_DIFF_LINES = 80


def without_game_prose(value: Any) -> Any:
    """Replace localized names and descriptions by a digest. Game text does not belong in the repository."""
    if isinstance(value, dict):
        return {k: _digest(v) if k in ("name_i18n", "desc", "description", "descriptions") else without_game_prose(v)
                for k, v in value.items()}
    if isinstance(value, list):
        return [without_game_prose(v) for v in value]
    return value


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()[:16]


def assert_snapshot(case: unittest.TestCase, name: str, actual: Any) -> None:
    text = json.dumps(actual, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if out := os.environ.get("KR_SNAPSHOT_OUT"):
        Path(out, name).write_text(text, encoding="utf-8", newline="\n")
    path = SNAPSHOT_DIR / name
    if not path.is_file():
        case.fail(f"No reviewed snapshot {name}")
    expected = path.read_text(encoding="utf-8")
    if text != expected:
        diff = list(difflib.unified_diff(expected.splitlines(), text.splitlines(), "reviewed", "actual", lineterm="", n=2))
        more = f"\n... {len(diff) - MAX_DIFF_LINES} more lines" if len(diff) > MAX_DIFF_LINES else ""
        case.fail(f"{name} changed\n" + "\n".join(diff[:MAX_DIFF_LINES]) + more)
