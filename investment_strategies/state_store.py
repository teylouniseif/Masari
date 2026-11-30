"""
Locked, atomic access to the position state file (MAS-6, AGENTS.md bug #1).

The hourly scan and the 15-minute monitor both start on the hour and both
rewrite alpaca_sandbox_positions.json. The scan used to load the file at :00 and
save it ~10 minutes later, overwriting whatever the monitor saved in between:
exit reasons and IV updates were lost and the exit came back as a reconciled
trade.

The fix has three parts:

* every load-modify-save runs under an exclusive lock on a sidecar lock file;
* the scan does its slow work without the lock and reloads the file under the
  lock just before it places orders and saves (see the CLI);
* saves go to a temp file in the same directory and are renamed into place, so
  a crash mid-write can never leave a truncated state file.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import tempfile
import time
from typing import Any, Callable, Iterator


def lock_path_for(path: str) -> str:
    return f"{path}.lock"


@contextlib.contextmanager
def state_lock(path: str, timeout_seconds: float = 600.0) -> Iterator[None]:
    """
    Exclusive lock for a read-modify-write of `path`.

    Blocks until the other process releases it, up to timeout_seconds, after
    which it raises rather than proceeding without the lock. A monitor run that
    places limit exits holds it for a few minutes at most; the scan holds it
    only while it executes orders.
    """
    lock_file = lock_path_for(path)
    directory = os.path.dirname(os.path.abspath(lock_file))
    os.makedirs(directory, exist_ok=True)
    with open(lock_file, "a+") as handle:
        deadline = time.monotonic() + timeout_seconds
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Could not lock {path} within {timeout_seconds:.0f}s")
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_write_json(path: str, data: Any, default: Callable[[Any], Any] = str) -> None:
    """Write JSON to a temp file beside `path`, fsync it, then rename it into place."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, default=default)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
