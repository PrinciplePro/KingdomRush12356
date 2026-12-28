"""Tests may only write below the system temporary directory.

The play sandbox, game installs, saves and this repository are read-only here. An audit hook sees the
operation before it happens, so a violation fails the test and leaves the disk alone. It covers this
process, not children it starts.
"""

from __future__ import annotations

import os
import sys
import tempfile
from typing import Any

_ROOTS = tuple({os.path.normcase(f(tempfile.gettempdir())) for f in (os.path.abspath, os.path.realpath)})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# Event -> positions of the paths it changes.
_CHANGES = {
    "os.mkdir": (0,), "os.rmdir": (0,), "os.remove": (0,), "os.rename": (0, 1), "os.truncate": (0,),
    "os.link": (1,), "os.symlink": (1,), "os.chmod": (0,), "os.utime": (0,), "shutil.rmtree": (0,),
    "shutil.move": (0, 1), "shutil.copyfile": (1,),
}
_armed = False


def _allowed(path: Any) -> bool:
    if isinstance(path, int):
        return True  # already open
    full = os.path.normcase(os.path.abspath(os.fsdecode(path)))
    if full.startswith("\\\\.\\") or full == os.path.abspath(os.devnull):
        return True  # NUL and pipes
    if "__pycache__" in full.split(os.sep):
        return True  # the interpreter's own bytecode cache
    return any(full == root or full.startswith(root + os.sep) for root in _ROOTS)


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if event == "open":
        path, mode, flags = args
        writing = any(c in mode for c in "wax+") if isinstance(mode, str) else bool((flags or 0) & _WRITE_FLAGS)
        paths = (path,) if writing else ()
    elif event in _CHANGES:
        paths = tuple(args[i] for i in _CHANGES[event])
    else:
        return
    for path in paths:
        if path is not None and not _allowed(path):
            raise AssertionError(f"{event} outside the temporary directory: {path!r}")


def install() -> None:
    global _armed
    if not _armed:
        _armed = True
        sys.addaudithook(_hook)
