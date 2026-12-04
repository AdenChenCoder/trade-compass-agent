"""Concurrency utilities for thread-safe file store operations.

Pattern: per-path threading.Lock + atomic file replace for RMW operations.
Follows CooldownTracker's established pattern (risk/cooldown.py).
"""

from __future__ import annotations

import errno
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Callable

import fcntl
from pathlib import Path

_path_locks: dict[str, threading.Lock] = {}
_registry_lock = threading.Lock()


def get_path_lock(path: Path) -> threading.Lock:
    """Get or create a per-path lock for thread-safe file operations."""
    key = str(path.resolve())
    if key not in _path_locks:
        with _registry_lock:
            if key not in _path_locks:
                _path_locks[key] = threading.Lock()
    return _path_locks[key]


def atomic_write(path: Path, content: str) -> None:
    """Write content to file atomically via tempfile + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(content.encode("utf-8"))
        os.replace(tmp_path, str(path))
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


_transaction_depth = threading.local()
_LOCK_RETRY_SECONDS = .05


def _acquire_file_lock(fd: int, *, blocking: bool, check: Callable[[], None] | None) -> None:
    if not blocking or check is None:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return
    while True:
        check()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(_LOCK_RETRY_SECONDS)


@contextmanager
def file_transaction(path: Path, *, blocking: bool = True, reentrant: bool = True,
                     check: Callable[[], None] | None = None):
    """Serialize a store across threads, instances and processes; allow nesting.

    The lock file is permanent: replacing/unlinking it would split the lock domain.
    """
    key = str(path.resolve())
    depths = getattr(_transaction_depth, "paths", None)
    if depths is None:
        depths = _transaction_depth.paths = {}
    if depths.get(key, 0):
        if not reentrant:
            raise BlockingIOError(errno.EAGAIN, "File transaction is busy")
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = get_path_lock(path)
    if blocking and check is not None:
        check()
        while not lock.acquire(timeout=_LOCK_RETRY_SECONDS):
            check()
    elif not lock.acquire(blocking=blocking):
        raise BlockingIOError(errno.EAGAIN, "File transaction is busy")
    try:
        with path.open("a+") as handle:
            _acquire_file_lock(handle.fileno(), blocking=blocking, check=check)
            depths[key] = 1
            try:
                yield
            finally:
                depths.pop(key, None)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        lock.release()
