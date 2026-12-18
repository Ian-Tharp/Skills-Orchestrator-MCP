"""
Atomic JSON file writes, and the matching reads, shared by every store.

All writes go through a temp file in the target's directory followed by
``os.replace``, so readers never see a partial file. On Windows,
``os.replace`` fails with ``PermissionError`` while another process (for
example a second MCP server starting up at the same moment) has the target
open, so the replace is retried briefly. The reverse also happens: opening or
deleting a file fails with ``PermissionError`` while another process is
replacing it, so stores use ``open_text`` and ``unlink`` from here for files
that other processes may replace. A failed write never leaves its temp file
behind.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, TextIO, TypeVar

_ATTEMPTS = 10

_T = TypeVar("_T")


def _retry_sharing(op: Callable[[], _T], attempts: int = _ATTEMPTS) -> _T:
    """Run `op`, retrying for up to ~1 s while it raises ``PermissionError``."""
    for attempt in range(attempts - 1):
        try:
            return op()
        except PermissionError:
            time.sleep(0.02 * (attempt + 1))
    return op()


def open_text(path: Path) -> TextIO:
    """Open a UTF-8 file for reading, waiting out a concurrent replace on Windows.

    POSIX has no such conflict: there a ``PermissionError`` is real, so it is
    raised at once.
    """
    return _retry_sharing(
        lambda: path.open("r", encoding="utf-8"), _ATTEMPTS if os.name == "nt" else 1
    )


def unlink(path: Path) -> None:
    """Delete a file, waiting out a concurrent reader or replace on Windows."""
    _retry_sharing(path.unlink, _ATTEMPTS if os.name == "nt" else 1)


def write_temp_json(path: Path, data: Any) -> Path:
    """Write JSON to a temp file next to `path` (same dir, so a rename is atomic)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        delete=False,
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            json.dump(data, tmp, indent=2, default=str)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            tmp_path.unlink(missing_ok=True)
            raise
    return tmp_path


def replace_file(tmp_path: Path, path: Path) -> None:
    """``os.replace`` with a short retry for Windows sharing violations.

    On final failure the temp file is removed.
    """
    try:
        _retry_sharing(lambda: os.replace(tmp_path, path))
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    """Write JSON atomically (temp file + rename, retried on Windows)."""
    replace_file(write_temp_json(path, data), path)
